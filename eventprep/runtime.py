"""Everything the web app (and the simulator) calls: start a plan, answer, approve, move time,
change the sandbox calendar, recover after a crash."""
import json
import os
import sqlite3
import uuid
from datetime import timedelta

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from . import config, db, jobs, planner, understand, workflow
from .planner import Request, deser
from .providers import SandboxCalendar, SandboxMail
from .timeutil import at, iso, local, parse


# Save each workflow step to disk before starting the next one. LangGraph's default ("async") writes the
# checkpoint while the next step runs, so a hard crash in that step can lose the previous one (found by
# this repo's crash test: an approval was lost when the process died during booking).
DURABILITY = "sync"


class Runtime:
    def __init__(self, conn=None, checkpoint_path=None, engine=None, client=None, reconcile_emails=True, recheck=True):
        self.conn = conn or db.connect()
        self.cal, self.mail = SandboxCalendar(self.conn), SandboxMail(self.conn)
        path = checkpoint_path or config.CHECKPOINT_DB
        path.parent.mkdir(parents=True, exist_ok=True)
        self._ck = sqlite3.connect(path, check_same_thread=False)
        self.checkpointer = SqliteSaver(self._ck)
        self.engine = engine or ("claude" if understand.claude_available() else "rules")
        self._client = client
        self.reconcile_emails = reconcile_emails
        self.recheck = recheck
        self.graph = workflow.build(self)

    # ---------------------------------------------------------------- helpers
    def client(self):
        if self.engine != "claude":
            return None
        if self._client is None:
            import anthropic
            self._client = anthropic.Anthropic(max_retries=2, timeout=60)
        return self._client

    def now(self):
        return parse(db.get(self.conn, "now"))

    def people(self):
        return {r["email"]: dict(r) for r in self.conn.execute("SELECT * FROM people")}

    def world(self):
        return planner.World(self.cal, self.people(), db.get(self.conn, "user"))

    def cfg(self, plan_id):
        return {"configurable": {"thread_id": plan_id}}

    def set_plan(self, plan_id, **fields):
        fields = {k: v for k, v in fields.items() if v is not None}
        if fields:
            cols = ", ".join(f"{k}=?" for k in fields)
            self.conn.execute(f"UPDATE plans SET {cols} WHERE id=?", (*fields.values(), plan_id))

    def close(self):
        self._ck.close()

    # ---------------------------------------------------------------- plan lifecycle
    def start(self, goal: str) -> str:
        plan_id = "plan_" + uuid.uuid4().hex[:8]
        with db.lock():
            self.conn.execute("INSERT INTO plans(id, goal, title, status, version, created_at) VALUES(?,?,?,?,?,?)",
                              (plan_id, goal, None, "understanding", 0, db.get(self.conn, "now")))
            db.audit(self.conn, plan_id, "plan_started", goal=goal)
            self.graph.invoke({"plan_id": plan_id, "goal": goal, "answers": {}, "version": 0,
                               "active_actions": [], "ignored": []}, self.cfg(plan_id), durability=DURABILITY)
        return plan_id

    def start_with_request(self, req, title=None) -> str:
        """Skip the reading step: plan from a structured request (used by the simulator)."""
        plan_id = "plan_" + uuid.uuid4().hex[:8]
        with db.lock():
            self.conn.execute("INSERT INTO plans(id, goal, title, status, version, created_at) VALUES(?,?,?,?,?,?)",
                              (plan_id, "(structured request)", title or req.title, "planning", 0, db.get(self.conn, "now")))
            self.graph.invoke({"plan_id": plan_id, "goal": "", "answers": {}, "version": 0, "active_actions": [],
                               "ignored": [], "request": req.to_json(), "status": "preset"}, self.cfg(plan_id),
                              durability=DURABILITY)
        return plan_id

    def answer(self, plan_id, answers: dict):
        with db.lock():
            self._expect(plan_id, "questions")
            self.graph.invoke(Command(resume=answers), self.cfg(plan_id), durability=DURABILITY)

    def decide(self, plan_id, action: str, version: int):
        with db.lock():
            self._expect(plan_id, "approval")
            db.audit(self.conn, plan_id, f"user_{action}", version=version)
            self.graph.invoke(Command(resume={"action": action, "version": version}), self.cfg(plan_id), durability=DURABILITY)

    def _expect(self, plan_id, kind):
        pending = self.waiting_for(plan_id)
        if not pending or pending["type"] != kind:
            raise ValueError(f"This plan isn't waiting for {kind}.")

    def waiting_for(self, plan_id):
        st = self.graph.get_state(self.cfg(plan_id))
        vals = [i.value for t in st.tasks for i in t.interrupts]
        return vals[0] if vals else None

    def state(self, plan_id):
        st = self.graph.get_state(self.cfg(plan_id))
        return st.values, self.waiting_for(plan_id), st.next

    # ---------------------------------------------------------------- recovery
    def recover(self):
        """After a restart: finish any workflow step that was cut off, and settle uncertain emails."""
        resumed = []
        with db.lock():
            for p in db.rows(self.conn.execute("SELECT id FROM plans")):
                st = self.graph.get_state(self.cfg(p["id"]))
                if st.next and not any(t.interrupts for t in st.tasks):
                    db.audit(self.conn, p["id"], "resumed_after_restart", step=list(st.next))
                    self.graph.invoke(None, self.cfg(p["id"]), durability=DURABILITY)
                    resumed.append(p["id"])
            jobs.reconcile(self.conn, self.mail, self.reconcile_emails)
        return resumed

    # ---------------------------------------------------------------- time and change detection
    def advance(self, minutes: int | None = None, to_next=False):
        """Move sandbox time forward, running every job exactly when it falls due."""
        with db.lock():
            now = self.now()
            target = (jobs.next_due(self.conn) or now) if to_next else now + timedelta(minutes=minutes or 60)
            target = max(target, now)
            while True:
                due = jobs.next_due(self.conn)
                if not due or due > target:
                    break
                db.put(self.conn, "now", iso(max(due, self.now())))
                jobs.tick(self.conn, self.mail, self.reconcile_emails)
                self.check_changes()
            db.put(self.conn, "now", iso(target))
            jobs.tick(self.conn, self.mail, self.reconcile_emails)
            self.check_changes()

    def check_changes(self):
        """Compare live plans with the calendar; wake a plan's workflow if something it depends on changed."""
        now = self.now()
        for p in db.rows(self.conn.execute("SELECT id FROM plans WHERE status='active'")):
            values, waiting, _ = self.state(p["id"])
            if not waiting or waiting["type"] != "watching":
                continue
            req = Request.from_json(values["request"])
            change = None
            main = self.cal.get_event(req.main_event_id) if req.main_event_id else None
            if main and abs((parse(main["start_utc"]) - req.event_start).total_seconds()) > 60:
                change = {"type": "event_moved", "from": iso(req.event_start), "to": main["start_utc"],
                          "keys": [], "details": ["The event moved."]}
            elif now >= req.event_end:
                change = {"type": "finished"}
            else:
                actions = [deser(a) for a in values.get("active_actions", [])]
                own = {e["id"] for a in actions if a["kind"] in workflow.CAL and (e := self.cal.find_by_key(a["key"]))}
                broken, details = [], []
                tz = self.people()[db.get(self.conn, "user")]["tz"]
                from .timeutil import fmt
                for a in actions:
                    if a["kind"] in workflow.CAL and a["start"] > now and a["key"] not in values.get("ignored", []):
                        ok, blocker = self.cal.is_free(a["participants"], a["start"], a["end"], ignore_ids=own)
                        if not ok:
                            broken.append(a["key"])
                            details.append(f"\"{blocker['title']}\" now overlaps \"{a['title']}\" ({fmt(a['start'], tz)})")
                if broken:
                    change = {"type": "conflict", "keys": broken, "details": details}
            if change:
                db.audit(self.conn, p["id"], "change_detected", **change)
                self.graph.invoke(Command(resume=change), self.cfg(p["id"]), durability=DURABILITY)

    # ---------------------------------------------------------------- sandbox controls
    def add_conflict(self, plan_id):
        """Someone books a meeting over the plan's next calendar block (the rehearsal if there is one)."""
        with db.lock():
            values, _, _ = self.state(plan_id)
            actions = [deser(a) for a in (values.get("active_actions") or values["proposal"]["actions"])]
            future = [a for a in actions if a["kind"] in workflow.CAL and a["start"] > self.now()]
            target = next((a for a in future if a["kind"] == "rehearsal"), future[0] if future else None)
            if not target:
                raise ValueError("No upcoming block to conflict with.")
            other = [p for p in target["participants"] if p != db.get(self.conn, "user")] or target["participants"]
            title = "Urgent: incident review" if target["kind"] == "rehearsal" else "Escalation call"
            self.cal.add_external(title, target["start"] - timedelta(minutes=15), target["start"] + timedelta(minutes=30),
                                  other[0], target["participants"])
            db.audit(self.conn, plan_id, "sandbox_conflict_added", title=title, over=target["title"])
            self.check_changes()

    def reset(self):
        """Fresh sandbox: sample week, empty plans, and no saved workflow state."""
        from . import seed
        with db.lock():
            seed.demo(self.conn)
            for t in ("checkpoints", "writes"):
                try:
                    self._ck.execute(f"DELETE FROM {t}")
                except sqlite3.OperationalError:
                    pass
            self._ck.commit()

    def move_main_event(self, plan_id, days=1):
        with db.lock():
            values, _, _ = self.state(plan_id)
            req = Request.from_json(values["request"])
            if not req.main_event_id:
                raise ValueError("This plan isn't tied to a calendar event.")
            ev = self.cal.get_event(req.main_event_id)
            start, end = parse(ev["start_utc"]), parse(ev["end_utc"])
            tz = self.people()[db.get(self.conn, "user")]["tz"]
            d = local(start, tz).date() + timedelta(days=days)
            while d.weekday() >= 5:
                d += timedelta(days=1)
            new_start = at(d, 10, 0, tz)
            self.cal.move_event(ev["id"], new_start, new_start + (end - start))
            db.audit(self.conn, plan_id, "sandbox_event_moved", to=iso(new_start))
            self.check_changes()


def crash_now():
    os._exit(3)  # the real thing: the web server process dies; run.py restarts it


def as_json(x):
    return json.loads(json.dumps(x, default=str))
