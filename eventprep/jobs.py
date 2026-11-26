"""Scheduled work that runs whether or not anyone has the app open: reminder emails and in-app reminders.

Email is the hard part, because sending is not idempotent and a send can succeed without us hearing
about it (crash after the provider accepted it, or a lost response). So each job moves through:

    scheduled ➙ sending ➙ sent
                  └➙ unknown (no answer) ➙ reconcile ➙ sent, or back to scheduled

Before any retry, the worker asks the provider whether a message with this job's key was already sent
(Gmail: search the Sent folder for the Message-ID we chose). Only if it wasn't does it send again.
This gives zero duplicates in the failure cases tested here; it isn't a universal exactly-once guarantee
(e.g. if the provider's search lags behind its send, a duplicate is still possible).
"""
import json

from . import db
from .providers import LostResponse
from .timeutil import iso, parse


def schedule_email(conn, plan_id, key, send_at, sender, to, subject, body):
    conn.execute("INSERT OR IGNORE INTO jobs(plan_id, action_key, kind, due_utc, status, payload, updated_at) "
                 "VALUES(?,?,?,?,?,?,?)", (plan_id, key, "email", iso(send_at), "scheduled",
                                           json.dumps({"from": sender, "to": to, "subject": subject, "body": body}),
                                           db.get(conn, "now")))


def schedule_reminder(conn, plan_id, key, due, text):
    conn.execute("INSERT OR IGNORE INTO notifications(action_key, plan_id, text, due_utc) VALUES(?,?,?,?)",
                 (key, plan_id, text, iso(due)))


def cancel(conn, key) -> str:
    """Cancel a job that hasn't gone out. Returns its final status."""
    row = conn.execute("SELECT status FROM jobs WHERE action_key=?", (key,)).fetchone()
    if not row:
        conn.execute("DELETE FROM notifications WHERE action_key=? AND delivered_at IS NULL", (key,))
        return "cancelled"
    if row["status"] in ("scheduled",):
        conn.execute("UPDATE jobs SET status='cancelled', updated_at=? WHERE action_key=?", (db.get(conn, "now"), key))
        return "cancelled"
    return row["status"]  # sent / sending / unknown: too late to cancel cleanly


def _set(conn, job_id, status, result=None, attempts_inc=0):
    conn.execute("UPDATE jobs SET status=?, result=coalesce(?, result), attempts=attempts+?, updated_at=? WHERE id=?",
                 (status, json.dumps(result) if result is not None else None, attempts_inc, db.get(conn, "now"), job_id))


def reconcile(conn, mail, reconcile_first=True):
    """Resolve jobs whose outcome is uncertain (after a crash or a lost response)."""
    for j in db.rows(conn.execute("SELECT * FROM jobs WHERE status IN ('sending','unknown')")):
        if not reconcile_first:  # the naive version, kept for the eval: just try again
            _set(conn, j["id"], "scheduled")
            continue
        found = mail.find_sent(j["action_key"])
        if found:
            _set(conn, j["id"], "sent", {"message_id": found["id"], "sent_at": found["sent_at"], "reconciled": True})
            db.audit(conn, j["plan_id"], "email_reconciled", key=j["action_key"], message_id=found["id"])
        else:
            _set(conn, j["id"], "scheduled")
            db.audit(conn, j["plan_id"], "email_retry", key=j["action_key"], reason="not found in sent mail")


def tick(conn, mail, reconcile_first=True):
    """Run everything that's due at the sandbox's current time."""
    now = parse(db.get(conn, "now"))
    reconcile(conn, mail, reconcile_first)
    for j in db.rows(conn.execute("SELECT * FROM jobs WHERE status='scheduled' AND due_utc<=? ORDER BY due_utc",
                                  (iso(now),))):
        p = json.loads(j["payload"])
        _set(conn, j["id"], "sending", attempts_inc=1)   # committed before calling out: a crash leaves 'sending'
        try:
            mid = mail.send(j["action_key"], p["from"], p["to"], p["subject"], p["body"])
        except LostResponse:
            _set(conn, j["id"], "unknown")
            db.audit(conn, j["plan_id"], "email_outcome_unknown", key=j["action_key"])
            continue
        _set(conn, j["id"], "sent", {"message_id": mid, "sent_at": iso(now)})
        db.audit(conn, j["plan_id"], "email_sent", key=j["action_key"], message_id=mid, due=j["due_utc"])
    for n in db.rows(conn.execute("SELECT * FROM notifications WHERE delivered_at IS NULL AND due_utc<=?", (iso(now),))):
        conn.execute("UPDATE notifications SET delivered_at=? WHERE id=? AND delivered_at IS NULL", (iso(now), n["id"]))
        db.audit(conn, n["plan_id"], "reminder_delivered", text=n["text"])


def next_due(conn):
    a = conn.execute("SELECT min(due_utc) t FROM jobs WHERE status='scheduled'").fetchone()["t"]
    b = conn.execute("SELECT min(due_utc) t FROM notifications WHERE delivered_at IS NULL").fetchone()["t"]
    times = [t for t in (a, b) if t]
    return parse(min(times)) if times else None
