import os

os.environ.setdefault("PARSER_MODE", "rules")  # tests never call a real model

import pytest  # noqa: E402

from eventprep import db, providers, seed  # noqa: E402
from eventprep.runtime import Runtime  # noqa: E402

GOAL = ("I have a client presentation with Larkfield on Friday. Schedule prep time, set up a rehearsal, "
        "remind me to finish the slides, and prepare a reminder email for the attendees.")


@pytest.fixture
def paths(tmp_path):
    conn = db.connect(tmp_path / "app.db")
    seed.demo(conn)
    providers.on_crash = providers.default_crash
    yield conn, tmp_path / "checkpoints.db"
    conn.close()


@pytest.fixture
def make_rt(paths):
    """Build a runtime; calling it again simulates a restart (new process, same databases)."""
    made = []

    def make(**kw):
        if made:
            made[-1].close()
        rt = Runtime(paths[0], paths[1], engine="rules", **kw)
        made.append(rt)
        return rt
    yield make
    if made:
        made[-1].close()


@pytest.fixture
def rt(make_rt):
    return make_rt()


def proposal(rt, pid):
    return rt.state(pid)[0]["proposal"]


def approve(rt, pid):
    w = rt.waiting_for(pid)
    assert w and w["type"] == "approval", w
    rt.decide(pid, "approve", rt.state(pid)[0]["version"])


def agent_events(conn):
    return db.rows(conn.execute("SELECT * FROM events WHERE source='agent' AND status='confirmed' ORDER BY start_utc"))
