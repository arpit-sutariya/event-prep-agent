import json
import threading
import uuid
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from eventprep import db, providers, seed, understand
from eventprep.planner import deser
from eventprep.runtime import Runtime, crash_now
from eventprep.timeutil import fmt, local, parse

STATIC = Path(__file__).parent / "static"
BOOT_ID = uuid.uuid4().hex[:8]  # changes on every restart, so the page can tell it reconnected
RT: Runtime | None = None
RESUMED: list = []


@asynccontextmanager
async def lifespan(_app):
    global RT, RESUMED
    conn = db.connect()
    if not db.get(conn, "now"):
        seed.demo(conn)
    providers.on_crash = crash_now      # a "crash" really kills this process; run.py starts it again
    RT = Runtime(conn)
    RESUMED = RT.recover()              # finish anything a crash cut off, settle uncertain emails
    threading.Thread(target=lambda: understand.retrieve(conn, "warm up"), daemon=True).start()
    yield
    RT.close()


app = FastAPI(title="Event Prep Agent", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


def guard(fn, *args):
    try:
        return fn(*args)
    except ValueError as e:
        raise HTTPException(409, str(e))


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/health")
def health():
    return {"ok": True, "boot_id": BOOT_ID, "resumed_after_restart": RESUMED}


def _tz():
    return RT.people()[db.get(RT.conn, "user")]["tz"]


@app.get("/api/state")
def state():
    c, tz = RT.conn, _tz()
    now = RT.now()
    return {"now": now.isoformat(), "now_text": f"{fmt(now, tz)} {local(now, tz).tzname()}", "tz": tz,
            "user": db.get(c, "user"), "engine": RT.engine, "boot_id": BOOT_ID, "resumed": RESUMED,
            "people": db.rows(c.execute("SELECT email,name,tz,role,internal FROM people")),
            "documents": db.rows(c.execute("SELECT id,title,sender,received_at,body FROM documents ORDER BY received_at DESC")),
            "plans": db.rows(c.execute("SELECT id,title,goal,status,version FROM plans ORDER BY created_at DESC")),
            "faults": db.get(c, "faults", [])}


@app.get("/api/plans/{plan_id}")
def plan(plan_id: str):
    values, waiting, nxt = RT.state(plan_id)
    if not values:
        raise HTTPException(404)
    c, tz = RT.conn, _tz()
    actions = [deser(a) for a in (values.get("active_actions") or [])]
    live = []
    for a in actions:
        item = {"kind": a["kind"], "key": a["key"], "title": a.get("title") or a.get("subject") or a.get("text")}
        if a["kind"] in ("prep", "rehearsal"):
            ev = RT.cal.find_by_key(a["key"])
            item.update(when=f"{fmt(a['start'], tz)} to {fmt(a['end'], tz, with_day=False)}",
                        status=ev["status"] if ev else "not created", people=len(a["participants"]))
        elif a["kind"] == "email":
            j = c.execute("SELECT status, result FROM jobs WHERE action_key=?", (a["key"],)).fetchone()
            item.update(when=fmt(a["send_at"], tz), status=j["status"] if j else "not queued", to=a["to"],
                        result=json.loads(j["result"]) if j and j["result"] else None)
        else:
            n = c.execute("SELECT delivered_at FROM notifications WHERE action_key=?", (a["key"],)).fetchone()
            item.update(when=fmt(a["at"], tz), status="delivered" if n and n["delivered_at"] else "pending")
        live.append(item)
    proposal = values.get("proposal")
    if proposal:
        acts = sorted((deser(a) for a in proposal["actions"]), key=lambda a: a.get("start") or a.get("send_at") or a.get("at"))
        proposal = {**proposal, "items": [_describe(a, tz) for a in acts]}
    audit = db.rows(c.execute("SELECT sim_time, kind, detail FROM audit WHERE plan_id=? ORDER BY id DESC LIMIT 40", (plan_id,)))
    for a in audit:
        a["detail"] = json.loads(a["detail"])
        a["when"] = fmt(parse(a["sim_time"]), tz) if a["sim_time"] else ""
    return {"id": plan_id, "goal": values.get("goal"), "status": values.get("status"), "version": values.get("version"),
            "waiting": waiting, "next": list(nxt), "questions": values.get("questions") or [],
            "understanding": values.get("understanding"), "proposal": proposal, "live": live, "audit": audit}


def _describe(a, tz):
    if a["kind"] in ("prep", "rehearsal"):
        return {"kind": a["kind"], "title": a["title"], "when": f"{fmt(a['start'], tz)} to {fmt(a['end'], tz, with_day=False)}",
                "with": [p for p in a["participants"]][1:]}
    if a["kind"] == "email":
        return {"kind": "email", "title": a["subject"], "when": fmt(a["send_at"], tz), "with": a["to"], "body": a["body"]}
    return {"kind": "reminder", "title": a["text"], "when": fmt(a["at"], tz), "with": []}


class GoalIn(BaseModel):
    goal: str


@app.post("/api/plans")
def start(body: GoalIn):
    if not body.goal.strip():
        raise HTTPException(400, "Describe the event first.")
    pid = RT.start(body.goal.strip()[:1500])
    return plan(pid)


class AnswersIn(BaseModel):
    answers: dict[str, str]


@app.post("/api/plans/{plan_id}/answer")
def answer(plan_id: str, body: AnswersIn):
    guard(RT.answer, plan_id, body.answers)
    return plan(plan_id)


class DecisionIn(BaseModel):
    action: str
    version: int


@app.post("/api/plans/{plan_id}/decide")
def decide(plan_id: str, body: DecisionIn):
    if body.action not in ("approve", "reject"):
        raise HTTPException(400)
    guard(RT.decide, plan_id, body.action, body.version)
    return plan(plan_id)


@app.get("/api/calendar")
def calendar():
    tz, now = _tz(), RT.now()
    day0 = local(now, tz).date() - timedelta(days=local(now, tz).weekday())
    start = parse(f"{day0.isoformat()}T00:00:00+00:00") - timedelta(days=1)
    end = start + timedelta(days=9)
    user = db.get(RT.conn, "user")
    rows = db.rows(RT.conn.execute("SELECT * FROM events WHERE start_utc < ? AND end_utc > ? ORDER BY start_utc",
                                   (end.isoformat(), start.isoformat())))
    out = []
    for r in rows:
        people = [r["organizer"], *json.loads(r["attendees"])]
        if user not in people:
            continue
        s, e = local(parse(r["start_utc"]), tz), local(parse(r["end_utc"]), tz)
        out.append({"id": r["id"], "title": r["title"], "day": s.weekday(), "date": s.date().isoformat(),
                    "start": s.hour + s.minute / 60, "end": e.hour + e.minute / 60, "source": r["source"],
                    "status": r["status"], "label": f"{fmt(parse(r['start_utc']), tz, with_day=False)}"})
    days = [(day0 + timedelta(days=i)) for i in range(5)]
    n = local(now, tz)
    return {"days": [{"date": d.isoformat(), "label": d.strftime("%a %-d")} for d in days], "events": out,
            "now": {"day": n.weekday(), "hour": n.hour + n.minute / 60, "date": n.date().isoformat()}}


@app.get("/api/outbox")
def outbox():
    tz = _tz()
    jobs = db.rows(RT.conn.execute("SELECT plan_id, action_key, due_utc, status, attempts, payload, result FROM jobs ORDER BY due_utc"))
    for j in jobs:
        p = json.loads(j.pop("payload"))
        j.update(subject=p["subject"], to=p["to"], due=fmt(parse(j["due_utc"]), tz),
                 copies_sent=RT.conn.execute("SELECT count(*) FROM sent_mail WHERE message_key=?", (j["action_key"],)).fetchone()[0],
                 result=json.loads(j["result"]) if j["result"] else None)
    notes = db.rows(RT.conn.execute("SELECT text, due_utc, delivered_at FROM notifications ORDER BY due_utc"))
    for n in notes:
        n["due"] = fmt(parse(n["due_utc"]), tz)
    return {"emails": jobs, "reminders": notes}


class AdvanceIn(BaseModel):
    minutes: int | None = None
    to_next: bool = False


@app.post("/api/sandbox/advance")
def advance(body: AdvanceIn):
    RT.advance(minutes=body.minutes, to_next=body.to_next)
    return state()


class PlanRef(BaseModel):
    plan_id: str


@app.post("/api/sandbox/conflict")
def conflict(body: PlanRef):
    guard(RT.add_conflict, body.plan_id)
    return plan(body.plan_id)


@app.post("/api/sandbox/move")
def move(body: PlanRef):
    guard(RT.move_main_event, body.plan_id)
    return plan(body.plan_id)


class FaultIn(BaseModel):
    fault: str


FAULTS = {"crash_after_event_created", "crash_after_email_accepted", "lose_email_response", "crash_before_email_sent"}


@app.post("/api/sandbox/fault")
def fault(body: FaultIn):
    if body.fault not in FAULTS:
        raise HTTPException(400)
    providers.queue_fault(RT.conn, body.fault)
    return state()


@app.post("/api/sandbox/restart")
def restart():
    threading.Timer(0.3, crash_now).start()  # answer first, then the process exits; run.py brings it back
    return {"restarting": True}


@app.post("/api/sandbox/reset")
def reset():
    RT.reset()
    RESUMED.clear()
    return state()
