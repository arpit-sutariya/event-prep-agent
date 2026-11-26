"""From one sentence to a structured request, using every connected source:

1. the user's goal ("Client presentation Friday, schedule prep and a rehearsal...")
2. the inbox: briefs and notes, retrieved by meaning (RAG) and cited by paragraph
3. the calendar: an existing event that matches the goal

Each field records where it came from. If sources disagree, or something required is missing,
the workflow asks instead of guessing. Times are never computed by a model: dates and times are
parsed and resolved in code.
"""
import json
import os
import re
from datetime import date, datetime, timedelta
from functools import lru_cache

import numpy as np

from . import config, db
from .timeutil import at, local, parse

TZ_WORDS = {r"pacific|\bpt\b|\bpst\b|\bpdt\b": "America/Los_Angeles", r"eastern|\bet\b|\best\b|\bedt\b": "America/New_York",
            r"central|\bct\b|\bcst\b|\bcdt\b": "America/Chicago", r"london|\bgmt\b|\bbst\b|\buk time\b": "Europe/London"}
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
MONTHS = {m: i + 1 for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}
NUMBERS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "half an": 0.5, "1.5": 1.5}
STOP = set("a an the and or with for of on in at to my our we i have has is it this that next week day review meeting "
           "presentation call schedule set up prep time remind me reminder email attendees rehearsal finish slides "
           "prepare need about some please quick hours hour minutes minute work needs want would like could make "
           "sure book find also around before after thing things client clients team deck draft draft ready plus "
           "monday tuesday wednesday thursday friday saturday sunday january february march april june july august "
           "september october november december tomorrow today morning afternoon evening end will shall should "
           "then than them they their there what when where which while from into just only been being were more "
           "most other such very your here does done doing going okay help ready sure actually instead later "
           "exact confirm know think look plan give take keep send start starts last first second each every "
           "pacific eastern central london".split())
NEGATED = r"\b(no|skip|without|don't need|do not need|not doing|no need for)\b[^.]{0,25}"


# ------------------------------------------------------------------ small parsers
def _num(s):
    s = s.strip().lower()
    return NUMBERS.get(s, None) if not re.match(r"^\d+(\.\d+)?$", s) else float(s)


def _sentences(text):
    return [s for s in re.split(r"(?<=[.!?])\s+|\n+", text) if s.strip()]


PREP_CLAUSE = r"rehears|dry[- ]run|run[- ]?through|draft|remind|slides (done|ready)"


def _event_clause(sentence):
    """The part of a sentence that can describe the event itself: everything before a clause about
    the rehearsal, draft or reminder ("Investor call Friday 11am, and remind me..." -> "Investor call Friday 11am")."""
    m = re.search(PREP_CLAUSE, sentence, re.I)
    return sentence if not m else sentence[:m.start()]


def find_day(text, now, tz) -> date | None:
    t = text.lower()
    today = local(now, tz).date()
    if re.search(r"\btomorrow\b", t):
        return today + timedelta(days=1)
    if re.search(r"\btoday\b", t):
        return today
    m = re.search(r"\b(" + "|".join(MONTHS) + r")[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b", t) or \
        re.search(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(" + "|".join(MONTHS) + r")[a-z]*\b", t)
    if m:
        a, b = m.groups()
        month, dom = (MONTHS[a[:3]], int(b)) if a[:3] in MONTHS else (MONTHS[b[:3]], int(a))
        year = today.year + (1 if month < today.month - 6 else 0)
        return date(year, month, dom)
    m = re.search(r"\b(next\s+)?(" + "|".join(WEEKDAYS) + r")\b", t)
    if m:
        wd = WEEKDAYS.index(m.group(2))
        d = today + timedelta(days=(wd - today.weekday()) % 7 or 7)
        if m.group(1) and d.isocalendar()[1] == today.isocalendar()[1]:
            d += timedelta(days=7)
        return d
    return None


def find_time_range(text):
    """Returns ((h, m), (h, m) | None) or None. Handles '2pm', '2:00-3:00 PM', '14:00', 'noon'."""
    t = text.lower().replace("a.m.", "am").replace("p.m.", "pm")
    if re.search(r"\bnoon\b", t):
        return (12, 0), None
    m = re.search(r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\s*(?:-|–|to|until)\s*(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b", t)
    if m:
        h1, m1, ap1, h2, m2, ap2 = m.groups()
        ap1 = ap1 or ap2
        return _hm(h1, m1, ap1), _hm(h2, m2, ap2)
    m = re.search(r"\b(\d{1,2}):(\d{2})\s*(?:-|–|to|until)\s*(\d{1,2}):(\d{2})\b", t)
    if m:  # no am/pm: read as a clock range, and "12:30-1:30" as running past noon
        h1, m1, h2, m2 = (int(x) for x in m.groups())
        if h2 < h1:
            h2 += 12
        return (h1, m1), (h2, m2)
    m = re.search(r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b", t) or re.search(r"\b([01]?\d|2[0-3]):([0-5]\d)\b", t)
    if m:
        g = m.groups()
        return _hm(g[0], g[1], g[2] if len(g) > 2 else None), None
    return None


def _hm(h, m, ap):
    h, m = int(h), int(m or 0)
    if ap == "pm" and h < 12:
        h += 12
    if ap == "am" and h == 12:
        h = 0
    return h, m


def find_tz(text, default):
    for rx, tz in TZ_WORDS.items():
        if re.search(rx, text.lower()):
            return tz
    return default


def find_people(text, people, speaker=None, exclude=()):
    out = []
    low = text.lower()
    for email, p in people.items():
        first, full = p["name"].split()[0].lower(), p["name"].lower()
        if email.lower() in low or re.search(rf"\b{re.escape(full)}\b", low) or re.search(rf"\b{re.escape(first)}\b", low):
            out.append(email)
    if speaker and re.search(r"\b(me|myself)\b", low):
        out.append(speaker)
    return [e for e in dict.fromkeys(out) if e not in exclude]


def find_minutes(text, nouns):
    """'about 4 hours of work', '45-minute dry run', '2 hours to prepare' -> minutes."""
    t = text.lower()
    q = r"(\d+(?:\.\d+)?|an?|one|two|three|four|five|six|half an)"
    gap = r"(?:(?!\band\b|\bplus\b)[^.,;]){0,14}?"
    m = re.search(rf"{q}[\s-]*(hours?|hrs?|minutes?|mins?)\b{gap}\b({nouns})", t) or \
        re.search(rf"\b({nouns})\b{gap}{q}[\s-]*(hours?|hrs?|minutes?|mins?)\b", t)
    if not m:
        return None
    g = [x for x in m.groups() if x is not None]
    qty = next(x for x in g if _num(x) is not None)
    unit = next(x for x in g if re.match(r"(hours?|hrs?|minutes?|mins?)$", x))
    val = _num(qty) * (60 if unit.startswith("h") else 1)
    return int(round(val))


# ------------------------------------------------------------------ one text -> fields
def parse_text(text, now, user_tz, people, speaker, user):
    """Returns {field: value}. Only fields the text actually states."""
    f = {}
    sents = _sentences(text)
    tz = find_tz(text, user_tz)
    # the event itself: first sentence with a day mention that isn't about rehearsal/draft/reminder
    for s in map(_event_clause, sents):
        if not s:
            continue
        day = find_day(s, now, user_tz)
        if day:
            f["event_day"] = day
            tr = find_time_range(s)
            if tr:
                (h1, m1), end = tr
                f["event_start"] = at(day, h1, m1, find_tz(s, tz))
                if end:
                    f["event_end"] = at(day, end[0], end[1], find_tz(s, tz))
            m = re.search(r"(?:\bfor|,)\s*(\d+(?:\.\d+)?|an?|one|two|three|half an)[\s-]*(hours?|hrs?|minutes?|mins?)\b(?!\s*(?:of|to)\b)", s, re.I)
            if m:
                f["event_minutes"] = int(round(_num(m.group(1)) * (60 if m.group(2).lower().startswith("h") else 1)))
            break
    dur = find_minutes(text, r"meeting|presentation|review|call|session|update|demo|pitch|slot")
    if dur and "event_end" not in f and "event_minutes" not in f:
        f["event_minutes"] = dur
    prep = find_minutes(text, r"work|prep|preparation|prepare|prepping|to get ready")
    if prep:
        f["prep_minutes"] = prep
    for s in sents:
        if re.search(r"rehears|dry[- ]run|run[- ]?through|practice run|practice session", s, re.I):
            if re.search(NEGATED + r"(rehears|dry[- ]run|run[- ]?through|practice)", s, re.I):
                f["rehearsal"] = False
                continue
            f["rehearsal"] = True
            mins = find_minutes(s, r"rehears\w*|dry run|dry-run|run-through|run through|practice")
            if mins:
                f["rehearsal_minutes"] = mins
            d = find_day(s, now, user_tz)
            if d:
                f["rehearsal_day"] = d
            who = find_people(s, people, speaker, exclude=(user,))
            if who:
                f["rehearsal_with"] = who
        if re.search(r"\b(draft|slides|deck|materials)\b[^.]{0,50}\b(by|before)\b", s, re.I):
            d = find_day(re.split(r"\bby\b|\bbefore\b", s, flags=re.I)[-1], now, user_tz)
            if d:
                hour = 12 if re.search(r"noon|midday", s, re.I) else 10 if re.search(r"morning", s, re.I) else 17
                f["prep_deadline"] = at(d, hour, 0, user_tz)
        if re.search(r"remind me|reminder for me", s, re.I):
            f["slides_reminder"] = True
        if re.search(NEGATED + r"remind\w* (email|message)|no (email|reminder) (to|for) (the )?(clients?|attendees)", s, re.I):
            f["reminder_email"] = False
        elif re.search(r"(send|email|prepare|draft)[^.]{0,40}remind|remind\w*[^.]{0,60}\b(attendees|clients?|them|everyone|guests|hannah|marcus)\b|"
                     r"reminder (email|message)", s, re.I) and not re.search(r"remind me\b", s, re.I):
            f["reminder_email"] = True
            to = find_people(s, people, None, exclude=(user,))
            if to:
                f["reminder_to"] = to
        m = re.search(r"\b(one|a|1|two|2|three|3)\s+days?\s+(before|ahead|prior)|(\d+)\s+hours?\s+(before|ahead)|the morning of", s, re.I)
        if m and re.search(r"remind|send|email", s, re.I):
            if m.group(3):
                f["reminder_lead_hours"] = int(m.group(3))
            elif m.group(1):
                f["reminder_lead_hours"] = int(_num(m.group(1))) * 24
            else:
                f["reminder_lead_hours"] = 5
    m = re.search(r"\bagenda:\s*(.+)", text, re.I)
    if m:
        items = re.split(r"\s*\d\)\s*|\s*;\s*", m.group(1).strip().rstrip("."))
        items = [i.strip(" ,.") for i in items if i.strip(" ,.")]
        if items:
            f["agenda"] = "\n".join(f"{n}) {i[0].upper() + i[1:]}" for n, i in enumerate(items, 1))
    attendees = find_people(text, people, speaker)
    if attendees:
        f["attendees"] = attendees
    return f


# ------------------------------------------------------------------ retrieval over the inbox (RAG)
@lru_cache(maxsize=1)
def _embedder():
    from fastembed import TextEmbedding
    return TextEmbedding("BAAI/bge-small-en-v1.5", cache_dir=str(config.MODEL_CACHE))


def _norm(v):
    v = np.asarray(v, dtype=np.float32)
    return v / np.linalg.norm(v, axis=-1, keepdims=True)


def passages(conn):
    out = []
    for d in db.rows(conn.execute("SELECT * FROM documents ORDER BY received_at")):
        for i, para in enumerate([p.strip() for p in d["body"].split("\n\n") if p.strip()], 1):
            if len(para) > 25:
                out.append({"id": f"{d['id']}#p{i}", "doc": d["id"], "title": d["title"], "sender": d["sender"], "text": para})
    return out


_cache: dict = {}


def retrieve(conn, query, k=5, min_score=0.55, anchor_words=None):
    """Meaning-based search over inbox paragraphs. A document only counts if it shares a distinctive
    word with the goal (e.g. "Larkfield", "board"); embeddings alone rank a different client's brief
    almost as high. With no shared words, nothing is retrieved: an unrelated brief is worse than none."""
    ps = passages(conn)
    if not ps:
        return []
    anchor_words = anchor_words if anchor_words is not None else set()
    docs = {p["doc"]: (p["title"] + " " + " ".join(x["text"] for x in ps if x["doc"] == p["doc"])).lower() for p in ps}
    allowed = {d for d, text in docs.items() if any(re.search(rf"\b{re.escape(w)}", text) for w in anchor_words)}
    key = tuple(p["id"] + p["text"] for p in ps)
    if _cache.get("key") != key:
        _cache["key"], _cache["vecs"] = key, _norm(list(_embedder().embed([f"{p['title']}: {p['text']}" for p in ps])))
    q = _norm(list(_embedder().embed(["Represent this sentence for searching relevant passages: " + query]))[0])
    scores = _cache["vecs"] @ q
    order = [i for i in np.argsort(-scores) if ps[i]["doc"] in allowed and scores[i] >= min_score][:k]
    # a relevant document is an email or a page of notes: read all of it, best document first, in its own order
    docs_ranked = list(dict.fromkeys(ps[i]["doc"] for i in order))
    return [{**p, "score": round(float(scores[j]), 3)} for d in docs_ranked for j, p in enumerate(ps) if p["doc"] == d]


def anchors(conn, text):
    """Distinctive words (not common words, not people's names) used to tie a goal to events and documents."""
    names = {n.lower() for r in conn.execute("SELECT name FROM people") for n in r["name"].split()}
    return {w for w in re.findall(r"[a-z]{4,}", text.lower()) if w not in STOP and w not in names}


def proper_words(conn, texts):
    """Words written with a capital in the middle of a sentence or title (Larkfield, Brightwater):
    names of clients and projects. Ordinary words (review, workshop, roadmap) aren't."""
    skip = {n.lower() for r in conn.execute("SELECT name FROM people") for n in r["name"].split()} | set(WEEKDAYS) | STOP
    out = set()
    for t in texts:
        for part in re.split(r"[.!?:\n]+", t):
            words = re.findall(r"[A-Za-z][A-Za-z']+", part)
            out |= {w.lower() for w in words[1:] if w[0].isupper() and len(w) >= 4}
    return {w for w in out if w not in skip and w[:3] not in MONTHS}


def _goal_when(goal, now, tz):
    for s in map(_event_clause, _sentences(goal)):
        if not s:
            continue
        d = find_day(s, now, tz)
        if d:
            return d, find_time_range(s)
    return None, None


def match_calendar_event(conn, calendar, user, goal, now, when_text=None, strict=False):
    """The upcoming event on the user's calendar that the goal is about, or None for a new event.

    A shared client or project name (Larkfield) is enough: if the goal then gives a different time,
    the workflow asks which is right. Shared ordinary words (review, workshop, interview) only count
    when the goal's day and time agree with the event, or, if the goal gives no day, when a second
    clue agrees (a person in the title, "1:1")."""
    tz = local(now, "UTC") and db.get(conn, "user") and \
        conn.execute("SELECT tz FROM people WHERE email=?", (user,)).fetchone()["tz"]
    words = anchors(conn, goal) | set(re.findall(r"\b1:1\b", goal))
    if not words:
        return None
    events = [e for e in calendar.busy([user], now, now + timedelta(days=30))[user] if e["source"] != "agent"]
    docs = [r["title"] + "\n" + r["body"] for r in conn.execute("SELECT title, body FROM documents")]
    proper = proper_words(conn, [e["title"] for e in events] + docs + [goal])
    day, tr = _goal_when(when_text or goal, now, tz)
    first_names = {p["name"].split()[0].lower() for p in conn.execute("SELECT name FROM people")}
    goal_names = {n for n in first_names if re.search(rf"\b{n}\b", goal.lower())}
    best = None
    for e in events:
        title_words = set(re.findall(r"[a-z]{4,}|\b1:1\b", e["title"].lower()))
        overlap = words & title_words
        if not overlap:
            continue
        start = local(e["start"], tz)
        if overlap & proper and not strict:
            score = 10 + len(overlap)
        else:
            if day is not None:
                if start.date() != day or (tr and (start.hour, start.minute) != tr[0]):
                    continue
            elif len(overlap) + len(goal_names & title_words) < 2:
                continue
            score = len(overlap) + len(goal_names & title_words)
        if not best or score > best[0]:
            best = (score, e)
    return best[1] if best else None


def _tied(conn, goal, hits, cal_event):
    """Keep a retrieved document only if something specific ties it to this goal: a client or project
    name in both, two words of its title in the goal ("board update"), or the calendar event the goal
    is about. A shared ordinary word ("quarterly") isn't enough: that's how one client's brief would
    leak into another meeting's plan."""
    words = anchors(conn, goal)
    proper = proper_words(conn, [h["title"] + "\n" + h["text"] for h in hits] + [goal])
    ev_words = anchors(conn, cal_event["title"]) & proper_words(conn, [cal_event["title"]] + [h["text"] for h in hits]) if cal_event else set()
    keep = set()
    for d in {h["doc"] for h in hits}:
        text = " ".join(h["title"] + " " + h["text"] for h in hits if h["doc"] == d).lower()
        title = next(h["title"] for h in hits if h["doc"] == d).lower()
        if (words & proper and any(re.search(rf"\b{w}\b", text) for w in words & proper)) or \
           len(words & set(re.findall(r"[a-z]{4,}", title))) >= 2 or \
           (ev_words and any(re.search(rf"\b{w}\b", text) for w in ev_words)):
            keep.add(d)
    return [h for h in hits if h["doc"] in keep]


# ------------------------------------------------------------------ combine
REQUIRED_QUESTIONS = {
    "event_start": "When is it? (day and time, e.g. \"Tuesday Dec 8 at 10am\")",
    "attendees": "Who's attending? (names or emails)",
    "rehearsal_with": "Who should join the rehearsal?",
}


def understand(conn, calendar, goal: str, answers: dict, now: datetime, engine: str = "rules", client=None) -> dict:
    people = {r["email"]: dict(r) for r in conn.execute("SELECT * FROM people")}
    user = db.get(conn, "user")
    user_tz = people[user]["tz"]
    by_name = {p["name"]: e for e, p in people.items()}
    found, sources, quotes = {}, {}, {}
    usage = None

    def take(fields, source, quote=None, override=False):
        for k, v in fields.items():
            if v in (None, [], ""):
                continue
            if override or k not in found:
                found[k], sources[k] = v, source
                if quote:
                    quotes[k] = quote

    cal_event = None
    if engine != "claude":
        cal_event = match_calendar_event(conn, calendar, user, goal, now)
    hits = retrieve(conn, goal, anchor_words=anchors(conn, goal + " " + (cal_event["title"] if cal_event else "")))
    if engine != "claude" and not cal_event and hits:
        # the goal didn't name the event, but the brief it led to might ("Larkfield quarterly review: prep")
        cal_event = match_calendar_event(conn, calendar, user, hits[0]["title"], now, when_text=goal, strict=True)
    hits = _tied(conn, goal, hits, cal_event)
    if engine == "claude" and client is not None:
        from .claude_parse import extract
        fields, field_sources = extract(client, goal, hits, people, user, now, conn, calendar)
        usage = field_sources.pop("_usage", None)
        for k, v in fields.items():
            src = field_sources.get(k, "goal")
            quote = next((h["text"] for h in hits if src == f"doc:{h['id']}"), None)
            take({k: v}, src, quote)
        if found.get("main_event_id"):
            cal_event = calendar.get_event(found["main_event_id"])
    else:
        take(parse_text(goal, now, user_tz, people, user, user), "goal")
        # inbox: parse each relevant paragraph, with "me" meaning whoever wrote it
        for h in hits:
            speaker = by_name.get(h["sender"])
            take(parse_text(h["text"], now, user_tz, people, speaker, user), f"doc:{h['id']}", h["text"])

    conflicts = []
    if cal_event:
        start = cal_event.get("start") or parse(cal_event["start_utc"])
        end = cal_event.get("end") or parse(cal_event["end_utc"])
        ev_people = calendar.get_event(cal_event["id"])
        if found.get("event_start") and abs((found["event_start"] - start).total_seconds()) > 60 and "event_start" not in answers:
            conflicts.append(f"Your calendar has \"{cal_event['title']}\" at {start.astimezone(local(start, user_tz).tzinfo):%a %b %-d %-I:%M %p}, "
                             f"but {sources['event_start'].replace('doc:', 'the message ')} says "
                             f"{found['event_start'].astimezone(local(start, user_tz).tzinfo):%a %b %-d %-I:%M %p}. Which is right?")
        take({"event_start": start, "event_end": end, "title": cal_event["title"], "main_event_id": cal_event["id"],
              "attendees": [ev_people["organizer"]] + ev_people["attendees"]}, f"calendar:{cal_event['id']}", override=True)

    # answers to earlier questions win over everything
    for field_name, text in answers.items():
        a = parse_text(text, now, user_tz, people, user, user)
        if field_name == "event_start":
            day = find_day(text, now, user_tz)
            tr = find_time_range(text)
            if day and tr:
                (h, m), end = tr
                take({"event_start": at(day, h, m, find_tz(text, user_tz))}, "answer", text, override=True)
                if end:
                    take({"event_end": at(day, end[0], end[1], find_tz(text, user_tz))}, "answer", text, override=True)
        elif field_name in ("attendees", "rehearsal_with"):
            who = find_people(text, people, user if field_name == "attendees" else None, exclude=() if field_name == "attendees" else (user,))
            if who:
                take({field_name: who}, "answer", text, override=True)
        elif field_name == "conflict" and a.get("event_start"):
            take({"event_start": a["event_start"]}, "answer", text, override=True)
            conflicts = []
    if answers.get("conflict"):
        conflicts = []

    # fill defaults and derived fields
    if "title" not in found:
        m = re.search(r"(?:have|got|there's|is|prepare for|prep for|get ready for|for) (?:a|an|the|our) ([a-z][a-z' -]{3,40}?)(?: on | next | this | tomorrow| today| at | with |[.,]|$)", goal, re.I)
        m = m or re.match(r"\s*(?:a |an |the |our )?([a-z][a-z' -]{3,40}?)(?: on | next | this | tomorrow| today| at |,|\.)", goal, re.I)
        found["title"] = (m.group(1).strip().capitalize() if m else "Event")
        sources["title"] = "goal"
    if found.get("event_start") and "event_end" not in found:
        found["event_end"] = found["event_start"] + timedelta(minutes=found.get("event_minutes", 60))
    if "attendees" in found and user not in found["attendees"]:
        found["attendees"] = [user] + found["attendees"]
    internal = [e for e in found.get("attendees", []) if people.get(e, {}).get("internal") and e != user]
    if found.get("rehearsal") and not found.get("rehearsal_with") and internal:
        found["rehearsal_with"], sources["rehearsal_with"] = internal, "default: teammates attending"
    for k, v in (("prep_minutes", config.DEFAULT_PREP_MINUTES), ("rehearsal_minutes", config.DEFAULT_REHEARSAL_MINUTES),
                 ("reminder_lead_hours", config.DEFAULT_REMINDER_LEAD_HOURS)):
        if k not in found:
            found[k], sources[k] = v, "default"
    for flag, pattern in (("rehearsal", r"rehears|dry[- ]run|run[- ]?through|practice"),
                          ("reminder_email", r"remind\w*\s+(email|message)|email|remind\w* (the )?(attendees|clients?|them|everyone)"),
                          ("slides_reminder", r"remind me|slides|deck")):
        if flag not in found:
            found[flag] = bool(re.search(pattern, goal, re.I))
            sources[flag] = "goal" if found[flag] else "default: not asked for"

    questions = [{"field": "conflict", "text": c} for c in conflicts]
    if not found.get("event_start"):
        questions.append({"field": "event_start", "text": REQUIRED_QUESTIONS["event_start"]})
    elif found["event_start"] <= now:
        questions.append({"field": "event_start", "text": "That time has already passed. When is it?"})
    if (found.get("reminder_email") or found.get("rehearsal")) and len(found.get("attendees", [])) <= 1:
        questions.append({"field": "attendees", "text": REQUIRED_QUESTIONS["attendees"]})
    elif found.get("rehearsal") and not found.get("rehearsal_with"):
        questions.append({"field": "rehearsal_with", "text": REQUIRED_QUESTIONS["rehearsal_with"]})

    used_docs = sorted({s.split(":", 1)[1] for s in sources.values() if str(s).startswith("doc:")})
    citations = [{"id": h["id"], "title": h["title"], "text": h["text"], "fields": [k for k, s in sources.items() if s == f"doc:{h['id']}"]}
                 for h in hits if h["id"] in used_docs]
    return {"fields": found, "sources": sources, "questions": questions, "citations": citations,
            "retrieved": [{"id": h["id"], "score": h["score"]} for h in hits], "engine": engine,
            "usage": usage}


def to_request(fields):
    from .planner import Request
    keys = Request.__dataclass_fields__.keys()
    return Request(**{k: v for k, v in fields.items() if k in keys})


def claude_available():
    return bool(os.environ.get("ANTHROPIC_API_KEY")) and config.MODE != "rules"


def summarize_sources(u):
    return json.dumps(u["sources"], default=str)
