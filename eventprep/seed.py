"""The sample world for the demo: one busy week for Alex, colleagues in two US time zones,
clients in London and Chicago, and a brief from Alex's manager in the inbox.
Everything here is fictional."""
import json
from datetime import date, timedelta

from . import db
from .timeutil import at, iso

USER = "alex@sandbox.example"
PEOPLE = [
    # email, name, tz, start_hour, end_hour, internal, is_user, role
    (USER, "Alex Morgan", "America/Los_Angeles", 9, 17, 1, 1, "you"),
    ("priya@sandbox.example", "Priya Shah", "America/Los_Angeles", 9, 17, 1, 0, "teammate"),
    ("daniel@sandbox.example", "Daniel Kim", "America/New_York", 9, 17, 1, 0, "manager"),
    ("hannah@larkfield.example", "Hannah Weber", "Europe/London", 9, 17, 0, 0, "client, Larkfield Logistics"),
    ("marcus@larkfield.example", "Marcus Lee", "America/Chicago", 9, 17, 0, 0, "client, Larkfield Logistics"),
]
DEMO_WEEK = date(2026, 11, 30)  # Monday
LA = "America/Los_Angeles"

BRIEF = """Hi Alex,

The Larkfield quarterly review is on Friday, December 4, 2:00-3:00 PM Pacific. Hannah Weber and Marcus Lee will join from Larkfield, plus Priya and me.

Prep: the deck needs about 4 hours of work. Please have a draft ready by Wednesday end of day so I can review it.

Rehearsal: let's do a 45-minute dry run on Thursday with Priya and me.

Client reminder: send Hannah and Marcus a reminder with the agenda one day before.

Agenda: 1) Q3 delivery results, 2) Q4 shipment forecast, 3) contract renewal timeline.

Thanks,
Daniel"""

NOTES = """Larkfield kickoff call, October 2

Hannah Weber runs operations and is based in London, so late-afternoon Pacific times are evening for her.

Marcus Lee (finance, Chicago) asked for the agenda ahead of every review so he can bring numbers.

Next steps: quarterly reviews on the first Friday of each quarter's last month."""

BOARD = """Hi Alex, can you put together the board update? It'll be a short slot at the next board meeting. I'll confirm the exact time later. - Daniel"""


def reset(conn):
    for t in ("people", "events", "sent_mail", "documents", "plans", "jobs", "notifications", "audit", "settings"):
        conn.execute(f"DELETE FROM {t}")


def add_people(conn, people):
    conn.executemany("INSERT INTO people VALUES(?,?,?,?,?,?,?,?)", people)


def add_event(conn, eid, title, start, end, organizer, attendees, source="seed"):
    conn.execute("INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?,?)",
                 (eid, title, iso(start), iso(end), organizer, json.dumps(attendees), source, None, "confirmed", None))


def demo(conn):
    """The demo week, Mon Nov 30 to Fri Dec 4, 2026. Sandbox time starts Monday 8:00 AM Pacific."""
    with db.tx(conn):
        reset(conn)
        add_people(conn, PEOPLE)
        d = lambda n: DEMO_WEEK + timedelta(days=n)  # noqa: E731
        P, D = "priya@sandbox.example", "daniel@sandbox.example"
        n = 0

        def ev(day, h1, m1, h2, m2, title, attendees, organizer=USER, with_alex=True):
            nonlocal n
            n += 1
            people = [a for a in attendees if a != organizer]
            if with_alex and organizer != USER:
                people.append(USER)
            add_event(conn, f"seed_{n:02d}", title, at(d(day), h1, m1, LA), at(d(day), h2, m2, LA), organizer, people)

        for day in range(5):
            ev(day, 9, 30, 9, 45, "Daily standup", [P], organizer=D)
            ev(day, 12, 0, 12, 45, "Lunch", [])
        ev(0, 13, 0, 14, 0, "Team sync", [P], organizer=D)
        ev(0, 15, 0, 16, 30, "Customer workshop", [])
        ev(1, 10, 0, 12, 0, "Roadmap planning", [], organizer=D)
        ev(1, 14, 0, 15, 0, "Hiring interview", [])
        ev(2, 10, 0, 11, 0, "1:1 with Daniel", [], organizer=D)
        ev(2, 13, 30, 15, 30, "Q1 budget review", [])
        ev(3, 11, 0, 12, 0, "Customer call: Brightwater", [P])
        ev(3, 13, 0, 14, 0, "Design review", [], organizer=P, with_alex=False)
        ev(3, 8, 30, 9, 0, "Vendor check-in", [], organizer=D, with_alex=False)
        ev(4, 10, 0, 11, 0, "Weekly review", [], organizer=D)
        add_event(conn, "seed_main", "Larkfield quarterly review", at(d(4), 14, 0, LA), at(d(4), 15, 0, LA), D,
                  [USER, P, "hannah@larkfield.example", "marcus@larkfield.example"])
        conn.execute("INSERT INTO documents VALUES(?,?,?,?,?)",
                     ("brief", "Larkfield quarterly review: prep", "Daniel Kim", iso(at(d(0), 7, 40, LA)), BRIEF))
        conn.execute("INSERT INTO documents VALUES(?,?,?,?,?)",
                     ("notes", "Notes: Larkfield kickoff call", "Alex Morgan", iso(at(date(2026, 10, 2), 16, 0, LA)), NOTES))
        conn.execute("INSERT INTO documents VALUES(?,?,?,?,?)",
                     ("board", "Board update", "Daniel Kim", iso(at(d(0), 7, 55, LA)), BOARD))
        db.put(conn, "now", iso(at(d(0), 8, 0, LA)))
        db.put(conn, "faults", [])
        db.put(conn, "user", USER)
