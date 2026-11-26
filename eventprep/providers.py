"""The interface between the planner and the outside world (calendar + email).

`SandboxCalendar` and `SandboxMail` implement it on a local database and behave like the real
services in the ways that matter for reliability:
- creating a calendar event with an id you choose is idempotent (Google Calendar lets clients set the
  event id; inserting the same id again is rejected as a duplicate, which the adapter treats as "already done"),
- sending email is NOT idempotent: sending twice delivers twice, like Gmail's send endpoint,
- either call can fail after the provider did the work (a crash, or a response lost on the way back).

Faults are injected on purpose so recovery can be demonstrated and tested.
A Google adapter would implement the same methods (see GOOGLE.md).
"""
import json
import uuid
from datetime import datetime
from typing import Protocol

from . import db
from .timeutil import iso, overlaps, parse


class SimulatedCrash(BaseException):
    """Stands in for the process dying. BaseException so ordinary `except Exception` can't swallow it."""


class LostResponse(TimeoutError):
    """The provider did the work but the reply never arrived, so the caller can't know it succeeded."""


def default_crash():
    raise SimulatedCrash("simulated crash")


on_crash = default_crash  # the web server replaces this with a real process exit


class Calendar(Protocol):
    def busy(self, emails: list[str], start: datetime, end: datetime) -> dict[str, list[dict]]: ...
    def get_event(self, event_id: str) -> dict | None: ...
    def find_by_key(self, key: str) -> dict | None: ...
    def create_event(self, key: str | None, title: str, start: datetime, end: datetime,
                     organizer: str, attendees: list[str]) -> dict: ...
    def cancel_event(self, event_id: str) -> None: ...


class Mail(Protocol):
    def send(self, key: str, sender: str, recipients: list[str], subject: str, body: str) -> str: ...
    def find_sent(self, key: str) -> dict | None: ...


def _fault(conn, name) -> bool:
    """Consume one queued fault with this name, if any."""
    with db.lock():
        faults = db.get(conn, "faults", [])
        if name in faults:
            faults.remove(name)
            db.put(conn, "faults", faults)
            return True
    return False


def queue_fault(conn, name):
    with db.lock():
        db.put(conn, "faults", db.get(conn, "faults", []) + [name])


def _event(row) -> dict:
    e = dict(row)
    e["attendees"] = json.loads(e["attendees"])
    return e


class SandboxCalendar:
    def __init__(self, conn):
        self.conn = conn

    def busy(self, emails, start, end):
        out = {e: [] for e in emails}
        rows = db.rows(self.conn.execute(
            "SELECT * FROM events WHERE status='confirmed' AND start_utc < ? AND end_utc > ?", (iso(end), iso(start))))
        for r in rows:
            people = {r["organizer"], *json.loads(r["attendees"])}
            for e in emails:
                if e in people:
                    out[e].append({"id": r["id"], "title": r["title"], "start": parse(r["start_utc"]),
                                   "end": parse(r["end_utc"]), "action_key": r["action_key"], "source": r["source"]})
        return out

    def is_free(self, emails, start, end, ignore_ids=()):
        for blocks in self.busy(emails, start, end).values():
            for b in blocks:
                if b["id"] not in ignore_ids and overlaps(start, end, b["start"], b["end"]):
                    return False, b
        return True, None

    def get_event(self, event_id):
        row = self.conn.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
        return _event(row) if row else None

    def find_by_key(self, key):
        row = self.conn.execute("SELECT * FROM events WHERE action_key=?", (key,)).fetchone()
        return _event(row) if row else None

    def create_event(self, key, title, start, end, organizer, attendees):
        if key:
            existing = self.find_by_key(key)
            if existing:  # same client-chosen id: the provider refuses a second copy
                return existing
        eid = "ev_" + uuid.uuid4().hex[:10]
        self.conn.execute("INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?,?)",
                          (eid, title, iso(start), iso(end), organizer, json.dumps(attendees), "agent", key,
                           "confirmed", db.get(self.conn, "now")))
        if _fault(self.conn, "crash_after_event_created"):
            on_crash()
        return self.get_event(eid)

    def cancel_event(self, event_id):
        self.conn.execute("UPDATE events SET status='cancelled' WHERE id=?", (event_id,))

    # sandbox-only helpers (what other people do to the calendar)
    def add_external(self, title, start, end, organizer, attendees):
        eid = "ev_" + uuid.uuid4().hex[:10]
        self.conn.execute("INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?,?)",
                          (eid, title, iso(start), iso(end), organizer, json.dumps(attendees), "external", None,
                           "confirmed", db.get(self.conn, "now")))
        return eid

    def move_event(self, event_id, start, end):
        self.conn.execute("UPDATE events SET start_utc=?, end_utc=? WHERE id=?", (iso(start), iso(end), event_id))


class SandboxMail:
    def __init__(self, conn):
        self.conn = conn

    def send(self, key, sender, recipients, subject, body):
        if _fault(self.conn, "crash_before_email_sent"):
            on_crash()
        mid = "msg_" + uuid.uuid4().hex[:10]
        # The message key travels in a header (real adapter: a Message-ID we choose), so a sent message
        # can be found later even if we never got the reply.
        self.conn.execute("INSERT INTO sent_mail VALUES(?,?,?,?,?,?,?)",
                          (mid, key, sender, json.dumps(recipients), subject, body, db.get(self.conn, "now")))
        if _fault(self.conn, "crash_after_email_accepted"):
            on_crash()
        if _fault(self.conn, "lose_email_response"):
            raise LostResponse("no response from mail server")
        return mid

    def find_sent(self, key):
        row = self.conn.execute("SELECT * FROM sent_mail WHERE message_key=? ORDER BY sent_at LIMIT 1", (key,)).fetchone()
        return dict(row) if row else None
