"""Scheduling rules are code: working hours in each person's own time zone, deadlines, clock changes."""
from datetime import date, timedelta
from zoneinfo import ZoneInfo

from eventprep import db, seed
from eventprep.planner import Request, World, plan
from eventprep.providers import SandboxCalendar
from eventprep.timeutil import at, parse


def _world(conn, people):
    with db.tx(conn):
        seed.reset(conn)
        seed.add_people(conn, people)
        db.put(conn, "user", people[0][0])
    return World(SandboxCalendar(conn), {r["email"]: dict(r) for r in conn.execute("SELECT * FROM people")}, people[0][0])


def _rehearsal_case(conn, other_tz):
    w = _world(conn, [("me@x.example", "Me Person", "America/Los_Angeles", 9, 17, 1, 1, "you"),
                      ("other@x.example", "Oth Er", other_tz, 9, 17, 1, 0, "colleague")])
    ev = at(date(2026, 12, 4), 9, 0, "America/Los_Angeles")
    req = Request(title="Review", event_start=ev, event_end=ev + timedelta(hours=1), attendees=["me@x.example", "other@x.example"],
                  rehearsal=True, rehearsal_with=["other@x.example"], prep_minutes=120, reminder_email=False)
    return req, plan(req, w, at(date(2026, 11, 30), 8, 0, "America/Los_Angeles"), keep=[])


def test_rehearsal_fits_inside_everyones_working_hours(paths):
    conn, _ = paths
    req, out = _rehearsal_case(conn, "America/New_York")  # overlap: 9:00-14:00 Pacific
    reh = next(a for a in out["actions"] if a["kind"] == "rehearsal")
    for tz in ("America/Los_Angeles", "America/New_York"):
        s, e = reh["start"].astimezone(ZoneInfo(tz)), reh["end"].astimezone(ZoneInfo(tz))
        assert s.hour >= 9 and (e.hour, e.minute) <= (17, 0), (tz, s, e)
    assert reh["end"] <= req.event_start


def test_no_shared_hours_means_a_warning_not_an_antisocial_booking(paths):
    conn, _ = paths
    _, out = _rehearsal_case(conn, "Europe/London")  # 9-5 London ends at 9am Pacific: no overlap
    assert not [a for a in out["actions"] if a["kind"] == "rehearsal"]
    assert any("rehearsal" in w.lower() for w in out["warnings"])
    for a in out["actions"]:
        if a["kind"] == "prep":
            s = a["start"].astimezone(ZoneInfo("America/Los_Angeles"))
            assert 9 <= s.hour and a["end"].astimezone(ZoneInfo("America/Los_Angeles")).hour <= 17


def test_prep_finishes_before_the_deadline_and_avoids_busy_time(paths):
    conn, _ = paths
    w = _world(conn, [("me@x.example", "Me Person", "America/New_York", 9, 17, 1, 1, "you")])
    tz = "America/New_York"
    with db.tx(conn):
        for d in range(30, 31):
            seed.add_event(conn, "busy_mon", "Busy", at(date(2026, 11, d), 9, 0, tz), at(date(2026, 11, d), 15, 0, tz), "me@x.example", [])
    ev = at(date(2026, 12, 4), 14, 0, tz)
    deadline = at(date(2026, 12, 2), 17, 0, tz)
    req = Request(title="Talk", event_start=ev, event_end=ev + timedelta(hours=1), attendees=["me@x.example"],
                  prep_minutes=240, prep_deadline=deadline, rehearsal=False, reminder_email=False)
    out = plan(req, w, at(date(2026, 11, 30), 8, 0, tz), keep=[])
    prep = [a for a in out["actions"] if a["kind"] == "prep"]
    assert sum((a["end"] - a["start"]).total_seconds() / 60 for a in prep) == 240
    busy_end = at(date(2026, 11, 30), 15, 0, tz)
    for a in prep:
        assert a["end"] <= deadline
        assert not (a["start"] < busy_end and a["end"] > at(date(2026, 11, 30), 9, 0, tz))


def test_clock_change_week_keeps_local_hours(paths):
    """US clocks go back on Nov 1 2026: a block on Monday Nov 2 must still be 9-5 local, not shifted an hour."""
    conn, _ = paths
    w = _world(conn, [("me@x.example", "Me Person", "America/Chicago", 9, 17, 1, 1, "you")])
    tz = "America/Chicago"
    ev = at(date(2026, 11, 3), 10, 0, tz)
    req = Request(title="Review", event_start=ev, event_end=ev + timedelta(hours=1), attendees=["me@x.example"],
                  prep_minutes=240, rehearsal=False, reminder_email=False)
    out = plan(req, w, at(date(2026, 10, 30), 8, 0, tz), keep=[])
    for a in out["actions"]:
        if a["kind"] != "prep":
            continue
        s, e = a["start"].astimezone(ZoneInfo(tz)), a["end"].astimezone(ZoneInfo(tz))
        assert s.hour >= 9 and (e.hour, e.minute) <= (17, 0), (s, e)


def test_reminder_email_lands_in_the_senders_working_hours(rt):
    from tests.conftest import GOAL
    pid = rt.start(GOAL)
    email = next(a for a in rt.state(pid)[0]["proposal"]["actions"] if a["kind"] == "email")
    sent_at = parse(email["send_at"]).astimezone(ZoneInfo("America/Los_Angeles"))
    assert 9 <= sent_at.hour < 17 and sent_at.weekday() < 5
