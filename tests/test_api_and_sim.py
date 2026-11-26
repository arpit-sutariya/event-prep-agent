"""The web API on a throwaway database, and a short run of the reliability simulator."""
import pytest
from fastapi.testclient import TestClient

from eventprep import config, providers
from eval import simulate
from tests.conftest import GOAL


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "APP_DB", tmp_path / "app.db")
    monkeypatch.setattr(config, "CHECKPOINT_DB", tmp_path / "checkpoints.db")
    import app.main as main
    try:
        with TestClient(main.app) as c:
            yield c
    finally:
        providers.on_crash = providers.default_crash  # the app installs a real process exit


@pytest.fixture(autouse=True)
def in_process_crashes():
    providers.on_crash = providers.default_crash


def test_api_flow(client):
    assert client.get("/api/health").json()["ok"]
    p = client.post("/api/plans", json={"goal": GOAL}).json()
    plan = client.get(f"/api/plans/{p['id']}").json()
    assert plan["waiting"]["type"] == "approval"
    assert plan["understanding"]["citations"]
    v = plan["version"]
    r = client.post(f"/api/plans/{p['id']}/decide", json={"action": "approve", "version": v})
    assert r.status_code == 200
    again = client.post(f"/api/plans/{p['id']}/decide", json={"action": "approve", "version": v})
    assert again.status_code == 409  # not waiting for approval any more
    assert len([e for e in client.get("/api/calendar").json()["events"] if e["source"] == "agent"]) >= 2


@pytest.mark.parametrize("seed_n", range(12))
def test_simulator_invariants_hold(tmp_path, seed_n):
    out = simulate.run(seed_n, simulate.VARIANTS["full system"], tmp_path)
    for k in ("double_bookings_final", "booked_over_conflict", "outside_working_hours", "prep_after_deadline",
              "rehearsal_after_event", "duplicate_events", "orphan_events", "duplicate_emails", "emails_not_sent",
              "reminders_missed", "prep_short_without_warning"):
        assert out.get(k, 0) == 0, (k, out)
    assert out["plan_finished"] == 1


def test_simulator_checker_catches_problems(tmp_path):
    """Guard against a checker that always says 'fine': the ablations must show what they break."""
    found = 0
    for n in range(40):
        found += simulate.run(n, simulate.VARIANTS["no reconcile before email retry"], tmp_path).get("duplicate_emails", 0)
    assert found > 0
