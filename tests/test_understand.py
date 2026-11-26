"""Reading the goal, inbox and calendar: precedence, citations, questions, and no cross-client leakage."""
from eventprep import understand
from eventprep.providers import SandboxCalendar
from eventprep.timeutil import local, parse
from tests.conftest import GOAL


def run(conn, goal, answers=None):
    return understand.understand(conn, SandboxCalendar(conn), goal, answers or {}, parse(understand.db.get(conn, "now")))


def test_demo_goal_uses_calendar_and_brief_with_citations(paths):
    conn, _ = paths
    u = run(conn, GOAL)
    f, src = u["fields"], u["sources"]
    assert f["main_event_id"] == "seed_main" and src["event_start"] == "calendar:seed_main"
    assert local(f["event_start"], "America/Los_Angeles").strftime("%a %H:%M") == "Fri 14:00"
    assert f["prep_minutes"] == 240 and src["prep_minutes"].startswith("doc:brief")
    assert f["rehearsal_minutes"] == 45 and set(f["rehearsal_with"]) == {"priya@sandbox.example", "daniel@sandbox.example"}
    assert {c["id"].split("#")[0] for c in u["citations"]} == {"brief"}
    assert all(c["text"] for c in u["citations"])
    assert u["questions"] == []


def test_goal_beats_brief(paths):
    conn, _ = paths
    u = run(conn, "Prep for the Larkfield review on Friday. I only have time for 2 hours of prep.")
    assert u["fields"]["prep_minutes"] == 120 and u["sources"]["prep_minutes"] == "goal"


def test_disagreement_with_calendar_becomes_a_question(paths):
    conn, _ = paths
    u = run(conn, "The Larkfield quarterly review is Friday at 3pm.")
    assert [q["field"] for q in u["questions"]] == ["conflict"]


def test_another_meeting_does_not_pick_up_the_larkfield_brief(paths):
    conn, _ = paths
    u = run(conn, "Quarterly planning on Friday at 10am. Send everyone a reminder email 2 days before.")
    assert u["fields"].get("main_event_id") is None
    assert not any(str(s).startswith("doc:") for s in u["sources"].values())


def test_missing_time_is_asked_not_guessed(paths):
    conn, _ = paths
    u = run(conn, "Board update next week, Daniel will confirm the time.")
    assert "event_start" in [q["field"] for q in u["questions"]]
    assert "event_start" not in u["fields"]


def test_answer_fills_the_gap(paths):
    conn, _ = paths
    u = run(conn, "Board update next week, Daniel will confirm the time.", {"event_start": "Tuesday Dec 8 at 10am"})
    assert local(u["fields"]["event_start"], "America/Los_Angeles").strftime("%m-%d %H:%M") == "12-08 10:00"
    assert u["sources"]["event_start"] == "answer"
