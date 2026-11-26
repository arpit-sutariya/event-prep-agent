"""The workflow end to end: approval, restarts, stale approvals, changes, crashes, and email recovery."""
import json
from datetime import timedelta

from eventprep import db, providers
from eventprep.planner import deser
from tests.conftest import GOAL, agent_events, approve, proposal


def test_nothing_is_booked_or_sent_before_approval(rt):
    pid = rt.start(GOAL)
    assert rt.waiting_for(pid)["type"] == "approval"
    assert agent_events(rt.conn) == []
    assert rt.conn.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0


def test_approval_books_events_and_schedules_email(rt):
    pid = rt.start(GOAL)
    kinds = sorted(a["kind"] for a in proposal(rt, pid)["actions"])
    assert kinds.count("prep") >= 1 and "rehearsal" in kinds and "email" in kinds
    approve(rt, pid)
    assert len(agent_events(rt.conn)) == sum(k in ("prep", "rehearsal") for k in kinds)
    assert rt.conn.execute("SELECT status FROM jobs").fetchone()["status"] == "scheduled"
    assert rt.waiting_for(pid)["type"] == "watching"


def test_pending_approval_survives_a_restart(make_rt):
    rt = make_rt()
    pid = rt.start(GOAL)
    before = proposal(rt, pid)
    rt = make_rt()  # new process, same databases
    assert rt.recover() == []
    assert rt.waiting_for(pid)["type"] == "approval"
    assert proposal(rt, pid) == before
    approve(rt, pid)
    assert rt.waiting_for(pid)["type"] == "watching"


def test_stale_approval_is_rejected_and_replanned(rt):
    pid = rt.start(GOAL)
    reh = next(deser(a) for a in proposal(rt, pid)["actions"] if a["kind"] == "rehearsal")
    rt.cal.add_external("Someone else's meeting", reh["start"], reh["start"] + timedelta(minutes=30), "priya@sandbox.example", [])
    approve(rt, pid)  # approving the old version
    values = rt.state(pid)[0]
    assert rt.waiting_for(pid)["type"] == "approval", "the approval was for a plan that no longer fits"
    assert values["version"] == 2
    new = next(deser(a) for a in values["proposal"]["actions"] if a["kind"] == "rehearsal")
    assert new["start"] != reh["start"]
    assert agent_events(rt.conn) == [], "nothing is booked from a stale approval"
    assert rt.conn.execute("SELECT count(*) FROM audit WHERE kind='approval_stale'").fetchone()[0] == 1


def test_conflict_after_booking_proposes_a_diff_and_keeps_the_rest(rt):
    pid = rt.start(GOAL)
    approve(rt, pid)
    first = {e["action_key"]: e for e in agent_events(rt.conn)}
    rt.add_conflict(pid)
    values = rt.state(pid)[0]
    assert rt.waiting_for(pid)["type"] == "approval"
    assert values["proposal"]["diff"], "the new proposal says what changed"
    approve(rt, pid)
    after = agent_events(rt.conn)
    titles = [e["title"] for e in after]
    assert len(titles) == len(set((e["title"], e["start_utc"]) for e in after))
    kept = [k for k in first if any(e["action_key"] == k for e in after)]
    assert kept, "blocks the conflict didn't touch stay as they were"


def test_moved_event_triggers_replan(rt):
    pid = rt.start(GOAL)
    approve(rt, pid)
    rt.move_main_event(pid, days=1)  # Friday -> Monday
    assert rt.waiting_for(pid)["type"] == "approval"
    approve(rt, pid)
    req_start = rt.state(pid)[0]["request"]["event_start"]
    for e in agent_events(rt.conn):
        assert e["end_utc"] <= req_start


def test_email_is_sent_on_time_and_reminders_delivered(rt):
    pid = rt.start(GOAL)
    approve(rt, pid)
    job = rt.conn.execute("SELECT * FROM jobs").fetchone()
    rt.advance(to_next=True)
    while db.get(rt.conn, "now") < job["due_utc"]:
        rt.advance(to_next=True)
    job = rt.conn.execute("SELECT * FROM jobs").fetchone()
    assert job["status"] == "sent"
    assert json.loads(job["result"])["sent_at"] == job["due_utc"]
    assert rt.conn.execute("SELECT count(*) FROM sent_mail").fetchone()[0] == 1


def test_crash_while_booking_resumes_without_duplicates(make_rt):
    rt = make_rt()
    pid = rt.start(GOAL)
    providers.queue_fault(rt.conn, "crash_after_event_created")
    try:
        approve(rt, pid)
        raise AssertionError("expected the simulated crash")
    except providers.SimulatedCrash:
        pass
    assert len(agent_events(rt.conn)) == 1
    rt = make_rt()
    assert rt.recover() == [pid]
    n = sum(a["kind"] in ("prep", "rehearsal") for a in proposal(rt, pid)["actions"])
    events = agent_events(rt.conn)
    assert len(events) == n and len({e["action_key"] for e in events}) == n
    assert rt.waiting_for(pid)["type"] == "watching"


def _send_with_fault(make_rt, fault, reconcile=True):
    rt = make_rt(reconcile_emails=reconcile)
    pid = rt.start(GOAL)
    approve(rt, pid)
    due = rt.conn.execute("SELECT due_utc FROM jobs").fetchone()["due_utc"]
    providers.queue_fault(rt.conn, fault)
    try:
        while db.get(rt.conn, "now") < due:
            rt.advance(to_next=True)
    except providers.SimulatedCrash:
        rt = make_rt(reconcile_emails=reconcile)
        rt.recover()
    rt.advance(minutes=60)
    return rt


def test_crash_after_mail_accepted_is_reconciled_not_resent(make_rt):
    rt = _send_with_fault(make_rt, "crash_after_email_accepted")
    assert rt.conn.execute("SELECT count(*) FROM sent_mail").fetchone()[0] == 1
    job = rt.conn.execute("SELECT * FROM jobs").fetchone()
    assert job["status"] == "sent" and json.loads(job["result"])["reconciled"] is True


def test_lost_response_is_reconciled_not_resent(make_rt):
    rt = _send_with_fault(make_rt, "lose_email_response")
    assert rt.conn.execute("SELECT count(*) FROM sent_mail").fetchone()[0] == 1
    assert rt.conn.execute("SELECT count(*) FROM audit WHERE kind='email_outcome_unknown'").fetchone()[0] == 1


def test_crash_before_send_is_retried(make_rt):
    rt = _send_with_fault(make_rt, "crash_before_email_sent")
    assert rt.conn.execute("SELECT count(*) FROM sent_mail").fetchone()[0] == 1
    assert rt.conn.execute("SELECT count(*) FROM audit WHERE kind='email_retry'").fetchone()[0] == 1


def test_without_reconcile_the_same_failure_sends_twice(make_rt):
    """The ablation, as a test: this is the duplicate the reconcile step exists to prevent."""
    rt = _send_with_fault(make_rt, "lose_email_response", reconcile=False)
    assert rt.conn.execute("SELECT count(*) FROM sent_mail").fetchone()[0] == 2
