"""The Claude path, with a fake client: output is validated in code, and invented values are dropped."""
from types import SimpleNamespace

from eventprep import understand
from eventprep.providers import SandboxCalendar
from eventprep.timeutil import local, parse
from tests.conftest import GOAL


class FakeClient:
    def __init__(self, payload):
        self.payload, self.calls = payload, []
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kw):
        self.calls.append(kw)
        block = SimpleNamespace(type="tool_use", name="record_request", input=self.payload)
        return SimpleNamespace(content=[block], usage=SimpleNamespace(input_tokens=1200, output_tokens=180))


def test_valid_output_is_used_and_times_are_resolved_in_code(paths):
    conn, _ = paths
    client = FakeClient({"main_event_id": "seed_main", "event_day": "2026-12-04", "event_time": "14:00",
                         "event_tz": "America/Los_Angeles", "prep_minutes": 240, "rehearsal": True,
                         "rehearsal_with": ["priya@sandbox.example"], "reminder_email": True,
                         "reminder_to": ["hannah@larkfield.example"],
                         "sources": {"prep_minutes": "brief#p3", "event_day": "calendar"}})
    u = understand.understand(conn, SandboxCalendar(conn), GOAL, {}, parse(understand.db.get(conn, "now")), engine="claude", client=client)
    f = u["fields"]
    assert local(f["event_start"], "America/Los_Angeles").strftime("%a %H:%M") == "Fri 14:00"
    assert f["prep_minutes"] == 240 and u["sources"]["prep_minutes"] == "doc:brief#p3"
    assert u["usage"] == {"input_tokens": 1200, "output_tokens": 180}
    call = client.calls[0]
    assert call["tool_choice"] == {"type": "tool", "name": "record_request"}
    assert "Larkfield" in call["messages"][0]["content"]


def test_invented_people_events_and_citations_are_dropped(paths):
    conn, _ = paths
    client = FakeClient({"main_event_id": "made_up_event", "event_day": "2026-12-04", "event_time": "14:00",
                         "attendees": ["ceo@nowhere.example", "priya@sandbox.example"], "prep_minutes": 99999,
                         "sources": {"attendees": "secret_doc#p9"}})
    u = understand.understand(conn, SandboxCalendar(conn), "Prep for the review Friday 2pm", {}, parse(understand.db.get(conn, "now")),
                              engine="claude", client=client)
    f = u["fields"]
    assert f.get("main_event_id") != "made_up_event"
    assert "ceo@nowhere.example" not in f["attendees"]
    assert f["prep_minutes"] != 99999
    assert u["sources"]["attendees"] == "goal"  # a citation to a paragraph that wasn't retrieved isn't kept
