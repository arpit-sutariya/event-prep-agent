"""The LangGraph workflow, one thread per plan:

  understand ➙ (clarify ➙ understand)* ➙ propose ➙ approve ⏸ ➙ execute ➙ watch ⏸ ➙ propose ➙ approve ⏸ ...

⏸ = interrupt(): the graph stops, its state is saved by the SQLite checkpointer, and it resumes when
the user answers / approves, or when the app detects a change on the calendar. Because it's saved, a
plan waiting for approval survives a server restart.

Rules that make this safe (verified against LangGraph 1.2 in this repo's tests):
- Nodes that interrupt do nothing before interrupting: on resume they run again from the top.
- `execute` can be cut off by a crash and re-run from the top, so every side effect in it is idempotent:
  calendar events are created with a key and looked up first; jobs are inserted with a unique key.
- `execute` re-checks every slot just before booking it. If the calendar changed since the proposal,
  the approval is stale and the plan goes back to `propose`, never to a double booking.
"""
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from . import db, jobs, planner, understand
from .planner import Request, deser, ser
from .timeutil import fmt, iso, parse

CAL = ("prep", "rehearsal")


class State(TypedDict, total=False):
    plan_id: str
    goal: str
    answers: dict
    questions: list
    understanding: dict
    request: dict
    version: int
    proposal: dict
    decision: dict
    active_actions: list      # what's currently live on the calendar / in the job queue
    change: Any               # why we're replanning (stale approval, conflict, moved event)
    ignored: list             # conflicts the user chose to keep
    status: str
    goal_request: dict


def _pack(u):
    def show(v):
        if hasattr(v, "tzinfo") and v is not None and hasattr(v, "hour"):
            return iso(v)
        return v.isoformat() if hasattr(v, "isoformat") else v
    return {"fields": {k: {"value": show(v), "source": u["sources"].get(k)} for k, v in u["fields"].items()
                       if k not in ("event_day", "event_minutes")},
            "citations": u["citations"], "retrieved": u["retrieved"], "engine": u["engine"], "usage": u.get("usage")}


def _diff(old, new, tz):
    o = {(a["kind"], a["key"]): a for a in old}
    n = {(a["kind"], a["key"]): a for a in new}
    out = []
    for k, a in n.items():
        if k not in o:
            out.append({"change": "add", "kind": a["kind"], "text": planner.describe(a, tz)})
    for k, a in o.items():
        if k not in n:
            out.append({"change": "remove", "kind": a["kind"], "text": planner.describe(a, tz)})
    return out


def build(rt):
    def understand_node(state: State):
        if state.get("request") and not state.get("questions") and state.get("status") == "preset":
            return {"status": "planning"}  # request given directly (simulator, API): nothing to read
        u = understand.understand(rt.conn, rt.cal, state["goal"], state.get("answers", {}), rt.now(),
                                  engine=rt.engine, client=rt.client())
        packed = _pack(u)
        rt.set_plan(state["plan_id"], title=u["fields"].get("title"), status="needs_info" if u["questions"] else "planning")
        if u["questions"]:
            return {"questions": u["questions"], "understanding": packed, "status": "needs_info"}
        req = understand.to_request(u["fields"])
        return {"questions": [], "understanding": packed, "request": req.to_json(), "status": "planning"}

    def clarify_node(state: State):
        answers = interrupt({"type": "questions", "questions": state["questions"]})
        return {"answers": {**state.get("answers", {}), **answers}}

    def propose_node(state: State):
        req = Request.from_json(state["request"])
        now, world = rt.now(), rt.world()
        tz = world.people[world.user]["tz"]
        change = state.get("change") or {}
        live = [deser(a) for a in state.get("active_actions", [])]
        previous = live or [deser(a) for a in (state.get("proposal") or {}).get("actions", [])]
        keep, reason = [], None
        if change.get("type") == "event_moved":
            ev = rt.cal.get_event(req.main_event_id)
            req.event_start, req.event_end = parse(ev["start_utc"]), parse(ev["end_utc"])
            req.rehearsal_day = None  # "the day before" now means a different day
            keep = [a for a in live if a["kind"] == "prep" and a["end"] <= now]  # prep already done still counts
            reason = f"The event moved to {fmt(req.event_start, tz)}."
        elif change.get("type") in ("conflict", "stale"):
            broken = set(change["keys"])
            base = live if change["type"] == "conflict" else [deser(a) for a in state["proposal"]["actions"]]
            keep = [a for a in base if a["key"] not in broken and not (a["kind"] in CAL and a["start"] <= now)]
            reason = "; ".join(change["details"])
        p = planner.plan(req, world, now, keep=keep)
        version = state.get("version", 0) + 1
        for a in p["actions"]:
            a.setdefault("key", f"{state['plan_id']}:v{version}:{a['kind']}:{a['n']}")
        rt.set_plan(state["plan_id"], status="awaiting_approval", version=version, main_event_id=req.main_event_id)
        return {"request": req.to_json(), "version": version, "status": "awaiting_approval",
                "proposal": {"version": version, "actions": [ser(a) for a in p["actions"]], "warnings": p["warnings"],
                             "reason": reason, "diff": _diff(previous, p["actions"], tz) if previous else []}}

    def approve_node(state: State):
        decision = interrupt({"type": "approval", "version": state["version"]})
        return {"decision": decision}

    def after_approval(state: State):
        d = state.get("decision") or {}
        if d.get("action") == "approve":
            return "execute" if d.get("version") == state["version"] else "propose"
        return "rejected"

    def rejected_node(state: State):
        if state.get("active_actions"):  # a replan was turned down: keep the current plan, remember the choice
            keys = (state.get("change") or {}).get("keys", [])
            rt.set_plan(state["plan_id"], status="active")
            return {"status": "active", "ignored": state.get("ignored", []) + keys, "change": None}
        rt.set_plan(state["plan_id"], status="rejected")
        return {"status": "rejected"}

    def execute_node(state: State):
        plan_id, version = state["plan_id"], state["version"]
        actions = [deser(a) for a in state["proposal"]["actions"]]
        old = [deser(a) for a in state.get("active_actions", [])]
        now, world = rt.now(), rt.world()
        user = world.user
        own = {e["id"] for a in actions + old if a["kind"] in CAL and (e := rt.cal.find_by_key(a["key"]))}
        # 1. re-check every slot right before booking: approvals go stale when the calendar changes
        stale = []
        for a in actions:
            if not rt.recheck:  # ablation only: trust the approval without looking again
                break
            if a["kind"] not in CAL or (rt.cal.find_by_key(a["key"]) or {}).get("status") == "confirmed":
                continue
            ok, blocker = rt.cal.is_free(a["participants"], a["start"], a["end"], ignore_ids=own)
            if a["start"] <= now:
                stale.append((a["key"], f"{a['title']} was scheduled for a time that has passed"))
            elif not ok:
                stale.append((a["key"], f"\"{blocker['title']}\" was booked at {fmt(a['start'], world.people[user]['tz'])} "
                                        f"after you saw the plan, where \"{a['title']}\" was going to go"))
        if stale:
            db.audit(rt.conn, plan_id, "approval_stale", version=version, details=[d for _, d in stale])
            return {"status": "stale", "change": {"type": "stale", "keys": [k for k, _ in stale], "details": [d for _, d in stale]}}
        # 2. do it. Every step is idempotent, so a crash part-way through is safe to re-run.
        for a in actions:
            if a["kind"] in CAL:
                if not rt.cal.find_by_key(a["key"]):
                    free, blocker = rt.cal.is_free(a["participants"], a["start"], a["end"], ignore_ids=own)
                    if not free:  # only reachable with the re-check switched off; measured by the simulator
                        db.audit(rt.conn, plan_id, "booked_over_conflict", key=a["key"], blocker=blocker["title"])
                    ev = rt.cal.create_event(a["key"], a["title"], a["start"], a["end"], user,
                                             [p for p in a["participants"] if p != user])
                    db.audit(rt.conn, plan_id, "event_created", key=a["key"], event_id=ev["id"], title=a["title"])
            elif a["kind"] == "email":
                jobs.schedule_email(rt.conn, plan_id, a["key"], a["send_at"], user, a["to"], a["subject"], a["body"])
            elif a["kind"] == "reminder":
                jobs.schedule_reminder(rt.conn, plan_id, a["key"], a["at"], a["text"])
        # 3. undo what the new version replaced
        new_keys = {a["key"] for a in actions}
        warnings = []
        for a in old:
            if a["key"] in new_keys:
                continue
            if a["kind"] in CAL:
                ev = rt.cal.find_by_key(a["key"])
                if ev and ev["status"] == "confirmed":
                    rt.cal.cancel_event(ev["id"])
                    db.audit(rt.conn, plan_id, "event_cancelled", key=a["key"], title=a["title"])
            else:
                status = jobs.cancel(rt.conn, a["key"])
                if status == "sent":
                    warnings.append("The earlier reminder email had already been sent.")
        rt.set_plan(plan_id, status="active", version=version)
        db.audit(rt.conn, plan_id, "plan_executed", version=version)
        return {"status": "active", "active_actions": state["proposal"]["actions"], "change": None,
                "proposal": {**state["proposal"], "warnings": state["proposal"]["warnings"] + warnings}}

    def after_execute(state: State):
        return "propose" if state.get("status") == "stale" else "watch"

    def watch_node(state: State):
        change = interrupt({"type": "watching"})
        return {"change": change}

    def after_watch(state: State):
        return "finish" if (state.get("change") or {}).get("type") == "finished" else "propose"

    def finish_node(state: State):
        rt.set_plan(state["plan_id"], status="done")
        return {"status": "done"}

    g = StateGraph(State)
    for name, fn in (("understand", understand_node), ("clarify", clarify_node), ("propose", propose_node),
                     ("approve", approve_node), ("rejected", rejected_node), ("execute", execute_node),
                     ("watch", watch_node), ("finish", finish_node)):
        g.add_node(name, fn)
    g.add_edge(START, "understand")
    g.add_conditional_edges("understand", lambda s: "clarify" if s.get("questions") else "propose", ["clarify", "propose"])
    g.add_edge("clarify", "understand")
    g.add_edge("propose", "approve")
    g.add_conditional_edges("approve", after_approval, ["execute", "propose", "rejected"])
    g.add_conditional_edges("rejected", lambda s: "watch" if s.get("status") == "active" else END, ["watch", END])
    g.add_conditional_edges("execute", after_execute, ["propose", "watch"])
    g.add_conditional_edges("watch", after_watch, ["propose", "finish"])
    g.add_edge("finish", END)
    return g.compile(checkpointer=rt.checkpointer)
