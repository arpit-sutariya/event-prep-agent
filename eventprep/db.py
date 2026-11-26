import json
import sqlite3
import threading
from contextlib import contextmanager

from . import config

SCHEMA = """
-- ---------- sandbox "external" systems (what Google Calendar / Gmail would hold) ----------
CREATE TABLE IF NOT EXISTS people (
    email TEXT PRIMARY KEY, name TEXT, tz TEXT, start_hour INTEGER, end_hour INTEGER,
    internal INTEGER, is_user INTEGER, role TEXT);
CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY, title TEXT, start_utc TEXT, end_utc TEXT, organizer TEXT, attendees TEXT,
    source TEXT, action_key TEXT UNIQUE, status TEXT DEFAULT 'confirmed', created_at TEXT);
CREATE TABLE IF NOT EXISTS sent_mail (
    id TEXT PRIMARY KEY, message_key TEXT, sender TEXT, recipients TEXT, subject TEXT, body TEXT,
    sent_at TEXT);
CREATE TABLE IF NOT EXISTS documents (
    id TEXT PRIMARY KEY, title TEXT, sender TEXT, received_at TEXT, body TEXT);
-- ---------- the app's own state ----------
CREATE TABLE IF NOT EXISTS plans (
    id TEXT PRIMARY KEY, goal TEXT, title TEXT, status TEXT, version INTEGER, created_at TEXT,
    main_event_id TEXT, summary TEXT);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, plan_id TEXT, action_key TEXT UNIQUE, kind TEXT, due_utc TEXT,
    status TEXT, attempts INTEGER DEFAULT 0, payload TEXT, result TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT, action_key TEXT UNIQUE, plan_id TEXT, text TEXT, due_utc TEXT,
    delivered_at TEXT);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT, sim_time TEXT, plan_id TEXT, kind TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
"""

_lock = threading.RLock()


def connect(path=None) -> sqlite3.Connection:
    path = path or config.APP_DB
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)  # autocommit; explicit tx below
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    return conn


@contextmanager
def tx(conn):
    with _lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise


def lock():
    return _lock


def get(conn, key, default=None):
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return json.loads(row["value"]) if row else default


def put(conn, key, value):
    conn.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (key, json.dumps(value)))


def rows(cur):
    return [dict(r) for r in cur.fetchall()]


def audit(conn, plan_id, kind, **detail):
    conn.execute("INSERT INTO audit(sim_time, plan_id, kind, detail) VALUES(?,?,?,?)",
                 (get(conn, "now"), plan_id, kind, json.dumps(detail, default=str)))
