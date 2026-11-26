"""Reliability simulator.

Generates randomized worlds and drives the real workflow (LangGraph + checkpointer + job worker)
through them, then checks the outcome with independent code. Each run picks:
  - time zones for the user, colleagues and clients (London, New York, Chicago, Los Angeles),
    including weeks where clocks change (US and UK spring/fall),
  - random busy calendars for everyone,
  - random failures: crashes right after a calendar event is created, crashes before/after the mail
    server accepts an email, lost email responses,
  - random changes: a meeting booked between proposal and approval (stale approval), a meeting booked
    over a block after it was booked, the main event moving to another day.
A "crash" discards the runtime (all in-memory state) and starts a new one on the same databases,
then runs recovery, exactly like the web server restarting.

The same seeds are run three times: the full system, without the re-check before booking, and
without reconcile-before-retry for email, to show what each mechanism prevents.

    python -m eval.simulate            # 300 runs per variant
    python -m eval.simulate --runs 50
"""
import argparse
import json
import random
import shutil
import tempfile
import time
from collections import Counter
from datetime import date, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from eventprep import db, jobs, providers, seed
from eventprep.planner import Request, deser
from eventprep.runtime import Runtime
from eventprep.timeutil import at, iso, local, overlaps, parse

HERE = Path(__file__).parent
TZS = ["America/Los_Angeles", "America/New_York", "America/Chicago", "Europe/London"]
# (plan day, event day, label): DST weeks put a clock change between planning and the event
WEEKS = [(date(2026, 3, 5), date(2026, 3, 10), "US clocks go forward (Mar 8)"),
         (date(2026, 3, 26), date(2026, 3, 31), "UK clocks go forward (Mar 29)"),
         (date(2026, 10, 22), date(2026, 10, 27), "UK clocks go back (Oct 25)"),
         (date(2026, 10, 29), date(2026, 11, 3), "US clocks go back (Nov 1)"),
         (date(2026, 6, 8), date(2026, 6, 12), "no clock change"),
         (date(2026, 9, 14), date(2026, 9, 17), "no clock change"),
         (date(2026, 12, 2), date(2026, 12, 8), "no clock change")]
VARIANTS = {"full system": dict(recheck=True, reconcile_emails=True),
            "no re-check before booking": dict(recheck=False, reconcile_emails=True),
            "no reconcile before email retry": dict(recheck=True, reconcile_emails=False)}


def build_world(conn, rng):
    plan_day, event_day, week = rng.choice(WEEKS)
    user_tz = rng.choice(TZS)
    people = [("me@sim.example", "Sam User", user_tz, 9, 17, 1, 1, "you")]
    for i in range(2):
        people.append((f"col{i}@sim.example", f"Colleague{i} Smith", rng.choice(TZS), rng.choice([8, 9]), rng.choice([16, 17]), 1, 0, "colleague"))
    for i in range(2):
        people.append((f"client{i}@other.example", f"Client{i} Jones", rng.choice(TZS), 9, 17, 0, 0, "client"))
    with db.tx(conn):
        seed.reset(conn)
        seed.add_people(conn, people)
        n = 0
        d = plan_day - timedelta(days=1)
        while d <= event_day + timedelta(days=3):
            if d.weekday() < 5:
                for email, _, tz, h0, h1, *_ in people[:3]:
                    for _ in range(rng.randint(1, 5)):
                        start_h = rng.uniform(h0, h1 - 0.5)
                        s = at(d, int(start_h), rng.choice([0, 30]) if int(start_h) < h1 - 1 else 0, tz)
                        n += 1
                        others = [p[0] for p in people[:3] if p[0] != email and rng.random() < 0.25]
                        seed.add_event(conn, f"bg_{n}", "Busy", s, s + timedelta(minutes=rng.choice([30, 60, 90])), email, others)
            d += timedelta(days=1)
        ev_start = at(event_day, rng.choice([10, 11, 13, 14]), 0, user_tz)
        attendees = [p[0] for p in people[1:]]
        seed.add_event(conn, "main", "Quarterly review", ev_start, ev_start + timedelta(hours=1), people[0][0], attendees)
        db.put(conn, "now", iso(at(plan_day, 8, 0, user_tz)))
        db.put(conn, "faults", [])
        db.put(conn, "user", people[0][0])
    prep_deadline = None
    if rng.random() < 0.5:
        dl = event_day - timedelta(days=1)
        while dl.weekday() >= 5:
            dl -= timedelta(days=1)
        if dl > plan_day:
            prep_deadline = at(dl, 17, 0, user_tz)
    req = Request(title="Quarterly review", event_start=ev_start, event_end=ev_start + timedelta(hours=1),
                  attendees=[people[0][0]] + attendees, main_event_id="main",
                  prep_minutes=rng.choice([60, 120, 180, 240, 300]), prep_deadline=prep_deadline,
                  rehearsal=rng.random() < 0.85, rehearsal_with=[p[0] for p in people[1:3] if rng.random() < 0.7] or [people[1][0]],
                  reminder_email=rng.random() < 0.9, reminder_lead_hours=rng.choice([24, 48]),
                  reminder_to=[p[0] for p in people[3:]])
    return req, week, {p[0]: p for p in people}


class Driver:
    """Runs one scenario, restarting the runtime whenever a simulated crash happens."""

    def __init__(self, conn, ckpt, variant):
        self.conn, self.ckpt, self.variant = conn, ckpt, variant
        self.rt = Runtime(conn, ckpt, engine="rules", **variant)
        self.crashes = 0

    def restart(self):
        while True:
            self.crashes += 1
            self.rt.close()
            self.rt = Runtime(self.conn, self.ckpt, engine="rules", **self.variant)
            try:
                self.rt.recover()
                return
            except providers.SimulatedCrash:
                continue

    def do(self, fn):
        for _ in range(20):
            try:
                return fn(self.rt)
            except providers.SimulatedCrash:
                self.restart()
                if fn.__name__ == "<lambda>" and getattr(fn, "once", False):
                    return None
        raise RuntimeError("too many crashes")

    def approve_all(self, pid):
        for _ in range(8):
            w = self.rt.waiting_for(pid)
            if not w or w["type"] != "approval":
                return
            v = self.rt.state(pid)[0]["version"]
            try:
                self.rt.decide(pid, "approve", v)
            except providers.SimulatedCrash:
                self.restart()


def run(seed_n, variant, workdir):
    rng = random.Random(seed_n)
    conn = db.connect(workdir / "app.db")
    ckpt = workdir / "ckpt.db"
    req, week, people = build_world(conn, rng)
    import sqlite3
    with sqlite3.connect(ckpt) as k:
        for t in ("checkpoints", "writes"):
            try:
                k.execute(f"DELETE FROM {t}")
            except sqlite3.OperationalError:
                pass
    drv = Driver(conn, ckpt, variant)
    faults = [f for f, p in (("crash_after_event_created", .4), ("crash_after_email_accepted", .3),
                             ("crash_before_email_sent", .1), ("lose_email_response", .3)) if rng.random() < p]
    if "crash_after_event_created" in faults and rng.random() < .5:
        faults.append("crash_after_event_created")
    inject = {"stale": rng.random() < .3, "conflict_after": rng.random() < .3, "move": rng.random() < .2}
    for f in faults:
        providers.queue_fault(conn, f)

    pid = drv.do(lambda rt: rt.start_with_request(req))
    if inject["stale"]:  # someone books over a proposed block before the user clicks approve
        acts = [deser(a) for a in drv.rt.state(pid)[0]["proposal"]["actions"] if a["kind"] in ("prep", "rehearsal")]
        if acts:
            a = rng.choice(acts)
            drv.rt.cal.add_external("Booked by someone else", a["start"], a["start"] + timedelta(minutes=30), a["participants"][-1], [])
    drv.approve_all(pid)
    if inject["conflict_after"]:
        acts = [deser(a) for a in (drv.rt.state(pid)[0].get("active_actions") or []) if a["kind"] in ("prep", "rehearsal")]
        future = [a for a in acts if a["start"] > drv.rt.now()]
        if future:
            a = rng.choice(future)
            drv.rt.cal.add_external("Booked over a block", a["start"], a["end"], a["participants"][-1], [])
            drv.do(lambda rt: rt.check_changes())
            drv.approve_all(pid)
    if inject["move"]:
        drv.do(lambda rt: rt.move_main_event(pid, days=rng.choice([1, 2])))
        drv.approve_all(pid)
    final_req = Request.from_json(drv.rt.state(pid)[0]["request"])
    end = final_req.event_end + timedelta(hours=1)
    for _ in range(60):
        nd = jobs.next_due(conn)
        if not nd or nd > end:
            break
        drv.do(lambda rt: rt.advance(to_next=True))
        drv.approve_all(pid)
    drv.do(lambda rt: rt.advance(minutes=int((end - drv.rt.now()).total_seconds() // 60) + 1))
    values, waiting, _ = drv.rt.state(pid)
    out = check(conn, values, people, final_req, pid)
    out.update(week=week, crashes=drv.crashes, faults=faults, injected=[k for k, v in inject.items() if v],
               status=values.get("status"))
    drv.rt.close()
    conn.close()
    return out


def check(conn, values, people, req, pid):
    """Independent checks on the final state of the sandbox calendar and mailbox."""
    evs = db.rows(conn.execute("SELECT * FROM events WHERE status='confirmed'"))
    for e in evs:
        e["start"], e["end"], e["people"] = parse(e["start_utc"]), parse(e["end_utc"]), [e["organizer"], *json.loads(e["attendees"])]
    agent = [e for e in evs if e["source"] == "agent"]
    r = Counter()
    for a in agent:
        others = [e for e in evs if e["id"] != a["id"] and set(e["people"]) & set(a["people"])]
        if any(overlaps(a["start"], a["end"], e["start"], e["end"]) for e in others):
            r["double_bookings_final"] += 1
        for p in a["people"]:
            tz, h0, h1 = people[p][2], people[p][3], people[p][4]
            s, e = a["start"].astimezone(ZoneInfo(tz)), a["end"].astimezone(ZoneInfo(tz))
            if s.weekday() >= 5 or s.hour + s.minute / 60 < h0 or e.hour + e.minute / 60 > h1 or e.date() != s.date():
                r["outside_working_hours"] += 1
        if "Prep" in a["title"] and a["end"] > min(req.prep_deadline or req.event_start, req.event_start):
            r["prep_after_deadline"] += 1
        if "Rehearsal" in a["title"] and a["end"] > req.event_start:
            r["rehearsal_after_event"] += 1
    r["duplicate_events"] = sum(n - 1 for n in Counter((a["title"], a["start_utc"]) for a in agent).values() if n > 1)
    live = {a["key"] for a in values.get("active_actions", [])}
    r["orphan_events"] = sum(1 for a in agent if a["action_key"] not in live)
    prep_done = sum((a["end"] - a["start"]).total_seconds() / 60 for a in agent if "Prep" in a["title"])
    warned = any("prep" in w.lower() for w in (values.get("proposal") or {}).get("warnings", []))
    if prep_done < req.prep_minutes and not warned:
        r["prep_short_without_warning"] += 1
    r["booked_over_conflict"] = conn.execute("SELECT count(*) FROM audit WHERE kind='booked_over_conflict'").fetchone()[0]
    r["stale_approvals_caught"] = conn.execute("SELECT count(*) FROM audit WHERE kind='approval_stale'").fetchone()[0]
    sent = Counter(row["message_key"] for row in conn.execute("SELECT message_key FROM sent_mail"))
    r["duplicate_emails"] = sum(n - 1 for n in sent.values() if n > 1)
    jobs_ = db.rows(conn.execute("SELECT * FROM jobs"))
    r["emails_not_sent"] = sum(1 for j in jobs_ if j["status"] not in ("sent", "cancelled") and parse(j["due_utc"]) < req.event_end)
    for j in jobs_:
        if j["status"] == "sent" and j["result"]:
            res = json.loads(j["result"])
            late = (parse(res["sent_at"]) - parse(j["due_utc"])).total_seconds() / 60
            r["emails_sent_late"] += int(late > 0)
    r["emails_sent"] = sum(1 for j in jobs_ if j["status"] == "sent")
    r["reminders_missed"] = conn.execute("SELECT count(*) FROM notifications WHERE delivered_at IS NULL AND due_utc < ?",
                                         (iso(req.event_end),)).fetchone()[0]
    r["plan_finished"] = int(values.get("status") == "done")
    return dict(r)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=300)
    args = ap.parse_args()
    results = {}
    tmp = Path(tempfile.mkdtemp(prefix="sim-"))
    try:
        for name, variant in VARIANTS.items():
            wd = tmp / name.replace(" ", "_")
            wd.mkdir()
            t0 = time.time()
            rows = [run(i, variant, wd) for i in range(args.runs)]
            total = Counter()
            for row in rows:
                total.update({k: v for k, v in row.items() if isinstance(v, int)})
            results[name] = {"runs": args.runs, "seconds": round(time.time() - t0, 1), "totals": dict(total),
                             "runs_with_crashes": sum(1 for r in rows if r["crashes"]),
                             "dst_runs": sum(1 for r in rows if "clocks" in r["week"]),
                             "stale_injected": sum(1 for r in rows if "stale" in r["injected"]),
                             "conflict_injected": sum(1 for r in rows if "conflict_after" in r["injected"]),
                             "moves_injected": sum(1 for r in rows if "move" in r["injected"]),
                             "lost_responses": sum(r["faults"].count("lose_email_response") for r in rows)}
            print(f"{name}: {args.runs} runs in {results[name]['seconds']}s", flush=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    keys = ["double_bookings_final", "booked_over_conflict", "outside_working_hours", "prep_after_deadline",
            "rehearsal_after_event", "duplicate_events", "orphan_events", "prep_short_without_warning",
            "duplicate_emails", "emails_not_sent", "emails_sent_late", "reminders_missed"]
    full = results["full system"]
    print(f"\n{full['runs']} randomized runs per variant: {full['dst_runs']} across a clock change, "
          f"{full['runs_with_crashes']} with at least one crash ({full['totals'].get('crashes', 0)} crashes total), "
          f"{full['lost_responses']} lost email responses, {full['stale_injected']} stale approvals, "
          f"{full['conflict_injected']} conflicts after booking, {full['moves_injected']} moved events.\n")
    print(f"{'problem (count over all runs)':34}" + "".join(f"{n[:28]:>30}" for n in results))
    for k in keys:
        print(f"{k.replace('_', ' '):34}" + "".join(f"{results[n]['totals'].get(k, 0):>30}" for n in results))
    print(f"{'stale approvals caught':34}" + "".join(f"{results[n]['totals'].get('stale_approvals_caught', 0):>30}" for n in results))
    print(f"{'plans finished':34}" + "".join(f"{results[n]['totals'].get('plan_finished', 0):>30}" for n in results))
    print(f"{'emails sent':34}" + "".join(f"{results[n]['totals'].get('emails_sent', 0):>30}" for n in results))
    (HERE / "results").mkdir(exist_ok=True)
    (HERE / "results" / "simulation.json").write_text(json.dumps(results, indent=2))
    print("\nSaved eval/results/simulation.json")


if __name__ == "__main__":
    main()
