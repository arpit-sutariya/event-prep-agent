"""Turns a request into concrete, conflict-free actions. Pure code: no AI decides a time.

Rules:
- every block is inside each participant's working hours, in their own time zone (DST-aware),
- nothing overlaps an existing meeting of any participant, or another block in the same plan,
- prep finishes before the prep deadline (or the event), spread across days, earliest first,
- the rehearsal goes on the requested day (default: the business day before), before the event,
- the reminder email goes out `lead` hours before, moved into the sender's working hours,
- anything that doesn't fit becomes a visible warning, never a silent overlap.
"""
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta

from . import config
from .timeutil import at, ceil_to, fmt, local, overlaps, parse

STEP = timedelta(minutes=config.SLOT_MINUTES)


@dataclass
class Request:
    title: str
    event_start: datetime
    event_end: datetime
    attendees: list[str]
    main_event_id: str | None = None
    prep_minutes: int = config.DEFAULT_PREP_MINUTES
    prep_deadline: datetime | None = None
    rehearsal: bool = True
    rehearsal_minutes: int = config.DEFAULT_REHEARSAL_MINUTES
    rehearsal_with: list[str] = field(default_factory=list)
    rehearsal_day: date | None = None
    reminder_email: bool = True
    reminder_lead_hours: int = config.DEFAULT_REMINDER_LEAD_HOURS
    reminder_to: list[str] = field(default_factory=list)
    agenda: str | None = None
    slides_reminder: bool = True

    def to_json(self):
        d = asdict(self)
        for k in ("event_start", "event_end", "prep_deadline"):
            d[k] = d[k].isoformat() if d[k] else None
        d["rehearsal_day"] = self.rehearsal_day.isoformat() if self.rehearsal_day else None
        return d

    @classmethod
    def from_json(cls, d):
        d = dict(d)
        for k in ("event_start", "event_end", "prep_deadline"):
            d[k] = parse(d[k]) if d.get(k) else None
        d["rehearsal_day"] = date.fromisoformat(d["rehearsal_day"]) if d.get("rehearsal_day") else None
        return cls(**d)


class World:
    """What the planner needs to know: people (time zones, hours) and their busy times."""

    def __init__(self, calendar, people: dict, user: str):
        self.calendar, self.people, self.user = calendar, people, user

    def busy(self, emails, start, end, ignore_ids=()):
        out = []
        for blocks in self.calendar.busy(emails, start, end).values():
            out += [(b["start"], b["end"], b["title"]) for b in blocks if b["id"] not in ignore_ids]
        return out

    def hours(self, email, day: date):
        """A person's working window on a calendar day *in their own time zone*, as UTC datetimes."""
        p = self.people[email]
        return at(day, p["start_hour"], 0, p["tz"]), at(day, p["end_hour"], 0, p["tz"])


def _free(start, end, busy):
    """Free intervals inside [start, end) given busy intervals."""
    out, cur = [], start
    for b0, b1, _ in sorted(busy):
        if b1 <= cur or b0 >= end:
            continue
        if b0 > cur:
            out.append((cur, b0))
        cur = max(cur, b1)
    if cur < end:
        out.append((cur, end))
    return [(ceil_to(a, config.SLOT_MINUTES), b) for a, b in out if b - ceil_to(a, config.SLOT_MINUTES) >= STEP]


def _workdays(start: datetime, end: datetime, tz: str):
    d = local(start, tz).date()
    while d <= local(end, tz).date():
        if d.weekday() < 5:
            yield d
        d += timedelta(days=1)


def _place_prep(req, world, now, taken, warnings, minutes=None, first_n=1):
    user = world.user
    tz = world.people[user]["tz"]
    deadline = min(req.prep_deadline or req.event_start, req.event_start)
    earliest = ceil_to(now + timedelta(minutes=30), config.SLOT_MINUTES)
    remaining = req.prep_minutes if minutes is None else minutes
    blocks = []
    for per_day in (1, 2, 3):  # spread first; only stack blocks on one day if needed
        if remaining <= 0:
            break
        for day in _workdays(earliest, deadline, tz):
            if remaining <= 0:
                break
            if sum(1 for b in blocks if local(b[0], tz).date() == day) >= per_day:
                continue
            w0, w1 = world.hours(user, day)
            w0, w1 = max(w0, earliest), min(w1, deadline)
            if w1 - w0 < timedelta(minutes=config.PREP_BLOCK_MIN):
                continue
            busy = world.busy([user], w0, w1) + taken + [(b[0], b[1], "") for b in blocks]
            free = sorted(_free(w0, w1, busy), key=lambda iv: (-(iv[1] - iv[0]), iv[0]))
            for a, b in free:
                length = min(remaining, config.PREP_BLOCK_MAX, int((b - a).total_seconds() // 60))
                length -= length % config.SLOT_MINUTES
                if length >= min(config.PREP_BLOCK_MIN, remaining):
                    blocks.append((a, a + timedelta(minutes=length)))
                    remaining -= length
                    break
    if remaining > 0:
        want = req.prep_minutes if minutes is None else minutes
        done = want - remaining
        warnings.append(f"Only {done // 60}h {done % 60:02d}m of the {want // 60}h {want % 60:02d}m prep "
                        f"fits before {fmt(deadline, tz)}. Consider moving a meeting or starting sooner.")
    blocks.sort()
    return [{"kind": "prep", "n": first_n + i, "title": f"Prep: {req.title}", "start": a, "end": b,
             "participants": [user]} for i, (a, b) in enumerate(blocks)]


def _place_rehearsal(req, world, now, taken, warnings):
    user = world.user
    tz = world.people[user]["tz"]
    people = [user] + [p for p in req.rehearsal_with if p != user and p in world.people]
    dur = timedelta(minutes=req.rehearsal_minutes)
    target = req.rehearsal_day
    if not target:
        target = local(req.event_start, tz).date() - timedelta(days=1)
        while target.weekday() >= 5:
            target -= timedelta(days=1)
    earliest = ceil_to(now + timedelta(minutes=30), config.SLOT_MINUTES)
    # try the target day, then earlier days, then the event day itself (before the event)
    days, d = [target], target - timedelta(days=1)
    while d >= local(earliest, tz).date():
        if d.weekday() < 5:
            days.append(d)
        d -= timedelta(days=1)
    days.append(local(req.event_start, tz).date())
    for day in days:
        w0 = max([world.hours(p, day)[0] for p in people] + [earliest])
        w1 = min([world.hours(p, day)[1] for p in people] + [req.event_start - timedelta(minutes=30)])
        if w1 - w0 < dur:
            continue
        busy = world.busy(people, w0, w1) + taken
        for a, b in _free(w0, w1, busy):
            if b - a >= dur:
                if day != target:
                    warnings.append(f"No time for everyone on {target.strftime('%A')}, so the rehearsal is on "
                                    f"{day.strftime('%A')} instead.")
                return [{"kind": "rehearsal", "n": 1, "title": f"Rehearsal: {req.title}", "start": a, "end": a + dur,
                         "participants": people}]
    warnings.append("Couldn't find a time when everyone in the rehearsal is free before the event.")
    return []


def _email(req, world, now, warnings):
    user = world.user
    tz = world.people[user]["tz"]
    to = req.reminder_to or [a for a in req.attendees if not world.people.get(a, {}).get("internal", 1)] \
        or [a for a in req.attendees if a != user]
    if not to:
        warnings.append("No one to send the reminder email to.")
        return []
    send_at = req.event_start - timedelta(hours=req.reminder_lead_hours)
    day = local(send_at, tz).date()
    w0, w1 = world.hours(user, day)
    if day.weekday() >= 5 or not (w0 <= send_at < w1):
        # move to the sender's working hours: same day if possible, otherwise the previous business day
        if day.weekday() < 5 and send_at >= w1:
            send_at = w1 - timedelta(hours=1)
        else:
            d = day - timedelta(days=1)
            while d.weekday() >= 5:
                d -= timedelta(days=1)
            send_at = world.hours(user, d)[0] + timedelta(hours=1)
    if send_at <= now:
        send_at = ceil_to(now + timedelta(minutes=15), config.SLOT_MINUTES)
        warnings.append("It's already past the usual reminder time, so the email is set to go out shortly.")
    names = {e: world.people.get(e, {}).get("name", e) for e in to}
    first = ", ".join(n.split()[0] for n in names.values())
    times = "; ".join(f"{fmt(req.event_start, world.people[e]['tz'])} {local(req.event_start, world.people[e]['tz']).tzname()} "
                      f"for {names[e].split()[0]}" for e in to if e in world.people)
    agenda = f"\n\nAgenda:\n{req.agenda}" if req.agenda else ""
    sender = world.people[user]["name"]
    body = (f"Hi {first},\n\nA quick reminder about the {req.title}: {times}.{agenda}\n\n"
            f"Looking forward to it.\n\n{sender}")
    return [{"kind": "email", "n": 1, "to": to, "subject": f"Reminder: {req.title}", "body": body, "send_at": send_at}]


def _reminders(req, world, now):
    out = []
    if req.slides_reminder:
        due = (req.prep_deadline or req.event_start - timedelta(hours=24)) - timedelta(hours=2)
        out.append({"kind": "reminder", "n": 1, "text": f"Finish the materials for {req.title}", "at": max(due, now)})
    out.append({"kind": "reminder", "n": 2, "text": f"{req.title} starts in 1 hour", "at": req.event_start - timedelta(hours=1)})
    return [r for r in out if r["at"] >= now]


def time_warnings(req, world):
    """Flag attendees for whom the event falls at an antisocial local time (e.g. evening in London)."""
    out = []
    for e in req.attendees:
        p = world.people.get(e)
        if not p:
            continue
        t = local(req.event_start, p["tz"])
        if t.hour < 8 or t.hour >= 19:
            out.append(f"Heads-up: for {p['name']} this is {fmt(req.event_start, p['tz'])} {t.tzname()} local time.")
    return out


def plan(req: Request, world: World, now: datetime, keep: list[dict] | None = None) -> dict:
    """keep: already-executed actions to leave where they are (replanning only moves what's broken)."""
    warnings = time_warnings(req, world)
    keep = keep or []
    taken = [(a["start"], a["end"], a["title"]) for a in keep if a["kind"] in ("prep", "rehearsal")]
    kinds = {a["kind"] for a in keep}
    actions = list(keep)
    kept_prep = [a for a in keep if a["kind"] == "prep"]
    still_needed = req.prep_minutes - sum(int((a["end"] - a["start"]).total_seconds() // 60) for a in kept_prep)
    if still_needed > 0:
        prep = _place_prep(req, world, now, taken, warnings, minutes=still_needed,
                           first_n=max([a["n"] for a in kept_prep], default=0) + 1)
        actions += prep
        taken += [(a["start"], a["end"], a["title"]) for a in prep]
    if req.rehearsal and "rehearsal" not in kinds:
        actions += _place_rehearsal(req, world, now, taken, warnings)
    if req.reminder_email and "email" not in kinds:
        actions += _email(req, world, now, warnings)
    if "reminder" not in kinds:
        actions += _reminders(req, world, now)
    return {"actions": actions, "warnings": warnings}


def describe(a: dict, tz: str) -> str:
    if a["kind"] in ("prep", "rehearsal"):
        who = f" with {len(a['participants']) - 1} others" if len(a["participants"]) > 1 else ""
        return f"{fmt(a['start'], tz)} to {fmt(a['end'], tz, with_day=False)}{who}"
    if a["kind"] == "email":
        return f"send {fmt(a['send_at'], tz)} to {', '.join(a['to'])}"
    return f"{fmt(a['at'], tz)}: {a['text']}"


def ser(a: dict) -> dict:
    return {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in a.items()}


def deser(a: dict) -> dict:
    out = dict(a)
    for k in ("start", "end", "send_at", "at"):
        if out.get(k):
            out[k] = parse(out[k])
    return out
