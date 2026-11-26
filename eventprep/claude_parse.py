"""Optional: Claude extracts the request instead of the rule parser.

Claude returns days and wall-clock times as text; code turns them into UTC with zoneinfo, so a model
never does time-zone arithmetic. Anything that doesn't validate (an unknown person, an event id that
isn't on the calendar, a citation to a paragraph that wasn't retrieved) is dropped.
"""
from datetime import date, timedelta

from . import config
from .timeutil import at, fmt, local

TOOL = {
    "name": "record_request",
    "description": "Record what the user wants prepared. Leave a field out if no source states it.",
    "input_schema": {"type": "object", "properties": {
        "main_event_id": {"type": "string", "description": "id of the calendar event this is about, if one matches"},
        "title": {"type": "string"},
        "event_day": {"type": "string", "description": "YYYY-MM-DD"},
        "event_time": {"type": "string", "description": "HH:MM, 24-hour, in event_tz"},
        "event_end_time": {"type": "string"},
        "event_tz": {"type": "string", "description": "IANA time zone the time was given in"},
        "attendees": {"type": "array", "items": {"type": "string"}, "description": "emails from the directory"},
        "prep_minutes": {"type": "integer"},
        "prep_deadline_day": {"type": "string"}, "prep_deadline_time": {"type": "string"},
        "rehearsal": {"type": "boolean"}, "rehearsal_minutes": {"type": "integer"},
        "rehearsal_day": {"type": "string"},
        "rehearsal_with": {"type": "array", "items": {"type": "string"}},
        "reminder_email": {"type": "boolean"}, "reminder_lead_hours": {"type": "integer"},
        "reminder_to": {"type": "array", "items": {"type": "string"}},
        "agenda": {"type": "string"},
        "slides_reminder": {"type": "boolean"},
        "sources": {"type": "object", "additionalProperties": {"type": "string"},
                    "description": "for each field you filled: 'goal', 'calendar', or the paragraph id it came from"}},
        "required": ["sources"]},
}


def _day(s):
    try:
        return date.fromisoformat(s)
    except (TypeError, ValueError):
        return None


def _hm(s):
    try:
        h, m = s.split(":")
        return int(h), int(m)
    except (AttributeError, ValueError):
        return None


def extract(client, goal, hits, people, user, now, conn, calendar):
    tz = people[user]["tz"]
    upcoming = [e for e in calendar.busy([user], now, now + timedelta(days=30))[user] if e["source"] != "agent"]
    directory = "\n".join(f"- {p['name']} <{e}> ({p['role']}, {p['tz']})" for e, p in people.items())
    cal = "\n".join(f"- id={e['id']}: {e['title']}, {fmt(e['start'], tz)}" for e in upcoming)
    docs = "\n\n".join(f"[{h['id']}] from {h['sender']}, \"{h['title']}\":\n{h['text']}" for h in hits) or "(none)"
    prompt = (f"Today is {fmt(now, tz)} ({tz}). The user is {people[user]['name']} <{user}>.\n\nTheir goal:\n{goal}\n\n"
              f"People:\n{directory}\n\nUpcoming calendar:\n{cal}\n\nRelevant inbox paragraphs:\n{docs}\n\n"
              "Fill in what the sources state. In a paragraph, 'me' means its sender. Don't invent times or people.")
    resp = client.messages.create(model=config.MODEL, max_tokens=800, tools=[TOOL],
                                  tool_choice={"type": "tool", "name": "record_request"},
                                  messages=[{"role": "user", "content": prompt}])
    out = dict(next(b.input for b in resp.content if b.type == "tool_use"))
    valid_ids = {h["id"] for h in hits}
    src = {k: (v if v in ("goal", "calendar") or v in valid_ids else "goal") for k, v in (out.get("sources") or {}).items()}
    sources = {k: (f"doc:{v}" if v in valid_ids else v) for k, v in src.items()}
    emails = lambda xs: [x for x in (xs or []) if x in people]  # noqa: E731
    f = {}
    if out.get("main_event_id") in {e["id"] for e in upcoming}:
        f["main_event_id"] = out["main_event_id"]
    if out.get("title"):
        f["title"] = out["title"][:80]
    d, t = _day(out.get("event_day")), _hm(out.get("event_time"))
    ev_tz = out.get("event_tz") if out.get("event_tz") in {p["tz"] for p in people.values()} | {tz} else tz
    if d and t:
        f["event_start"] = at(d, *t, ev_tz)
        t2 = _hm(out.get("event_end_time"))
        if t2:
            f["event_end"] = at(d, *t2, ev_tz)
    for k in ("attendees", "rehearsal_with", "reminder_to"):
        if emails(out.get(k)):
            f[k] = emails(out[k])
    for k in ("prep_minutes", "rehearsal_minutes", "reminder_lead_hours"):
        if isinstance(out.get(k), int) and 0 < out[k] <= 60 * 24:
            f[k] = out[k]
    dd, dt = _day(out.get("prep_deadline_day")), _hm(out.get("prep_deadline_time")) or (17, 0)
    if dd:
        f["prep_deadline"] = at(dd, *dt, tz)
    if _day(out.get("rehearsal_day")):
        f["rehearsal_day"] = _day(out["rehearsal_day"])
    for k in ("rehearsal", "reminder_email", "slides_reminder"):
        if isinstance(out.get(k), bool):
            f[k] = out[k]
    if out.get("agenda"):
        f["agenda"] = out["agenda"][:600]
    if "event_start" in f and local(f["event_start"], tz).date() < local(now, tz).date():
        f.pop("event_start")
    usage = {"input_tokens": resp.usage.input_tokens, "output_tokens": resp.usage.output_tokens}
    sources["_usage"] = usage
    return f, sources
