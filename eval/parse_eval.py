"""Reading eval: does the assistant pull the right facts out of a goal (plus the inbox and calendar)?

Runs the 30 hand-labelled goals in eval/parse_cases.json through the full reading step
(calendar match + retrieval over the inbox + parsing) and compares each labelled field.

An error is "caught" when the assistant asked a question about it instead of planning
(the user gets a chance to fix it), and "silent" when it would have planned with a wrong value.

    python -m eval.parse_eval                  # rules engine (no API key needed)
    python -m eval.parse_eval --engine claude  # needs ANTHROPIC_API_KEY
"""
import argparse
import json
import tempfile
import time
from pathlib import Path

from eventprep import db, seed, understand
from eventprep.providers import SandboxCalendar
from eventprep.timeutil import fmt, local, parse

HERE = Path(__file__).parent
EMAIL = {"alex": "alex@sandbox.example", "priya": "priya@sandbox.example", "daniel": "daniel@sandbox.example",
         "hannah": "hannah@larkfield.example", "marcus": "marcus@larkfield.example"}
FIELD = {"main": "main_event_id", "start": "event_start", "end": "event_end", "prep": "prep_minutes", "deadline": "prep_deadline",
         "rehearsal": "rehearsal", "rmins": "rehearsal_minutes", "rwith": "rehearsal_with", "rday": "rehearsal_day",
         "reminder": "reminder_email", "rto": "reminder_to", "lead": "reminder_lead_hours", "attendees": "attendees",
         "slides": "slides_reminder"}
TZ = "America/Los_Angeles"


def got_value(key, fields):
    v = fields.get(FIELD[key])
    if key in ("start", "end", "deadline"):
        return local(v, TZ).strftime("%Y-%m-%d %H:%M") if v else None
    if key == "rday":
        return v.isoformat() if v else None
    if key in ("rwith", "rto", "attendees"):
        return sorted(v or [])
    if key in ("rehearsal", "reminder", "slides"):
        return bool(v)
    return v


def want_value(key, v):
    if key in ("rwith", "rto", "attendees"):
        return sorted(EMAIL[n] for n in v)
    return v


def client_for(engine):
    if engine != "claude":
        return None
    import anthropic
    return anthropic.Anthropic()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--engine", choices=["rules", "claude"], default="rules")
    ap.add_argument("--set", choices=["dev", "heldout"], default="dev",
                    help="dev: the 30 goals the parser was tuned on; heldout: 20 goals written afterwards")
    args = ap.parse_args()
    cases = json.loads((HERE / ("parse_cases.json" if args.set == "dev" else "parse_heldout.json")).read_text())["cases"]
    tmp = Path(tempfile.mkdtemp())
    conn = db.connect(tmp / "app.db")
    seed.demo(conn)
    cal = SandboxCalendar(conn)
    now = parse(db.get(conn, "now"))
    client = client_for(args.engine)

    checked = right = cases_right = caught = silent = 0
    q_right = 0
    per_field = {}
    latencies, tokens_in, tokens_out = [], 0, 0
    misses = []
    for c in cases:
        t0 = time.time()
        u = understand.understand(conn, cal, c["goal"], {}, now, engine=args.engine, client=client)
        latencies.append(time.time() - t0)
        if u.get("usage"):
            tokens_in += u["usage"].get("input_tokens", 0)
            tokens_out += u["usage"].get("output_tokens", 0)
        asked = sorted({q["field"] for q in u["questions"]})
        ok_case = True
        for key, want in c["expect"].items():
            if key == "questions":
                ok = asked == sorted(want)
                q_right += ok
                if not ok:
                    ok_case = False
                    misses.append((c["goal"], "questions", sorted(want), asked))
                continue
            if key == "docs":
                got = sorted({x["id"].split("#")[0] for x in u["retrieved"]})  # documents it found relevant
                ok = set(want) <= set(got)
            else:
                got, want = got_value(key, u["fields"]), want_value(key, want)
                ok = got == want
            checked += 1
            right += ok
            per_field.setdefault(key, [0, 0])
            per_field[key][0] += ok
            per_field[key][1] += 1
            if not ok:
                ok_case = False
                if asked:
                    caught += 1
                else:
                    silent += 1
                misses.append((c["goal"], key, want, got))
        cases_right += ok_case

    n = len(cases)
    print(f"engine: {args.engine}   set: {args.set}   cases: {n}")
    print(f"fields correct:       {right}/{checked} ({right / checked:.0%})")
    print(f"ask/don't-ask right:  {q_right}/{n}")
    print(f"cases fully correct:  {cases_right}/{n}")
    print(f"wrong fields where it asked a question anyway (caught): {caught}")
    print(f"wrong fields with no question (silent):                 {silent}")
    print(f"median latency: {sorted(latencies)[n // 2] * 1000:.0f} ms" + (f", tokens in/out: {tokens_in}/{tokens_out}" if tokens_in else ""))
    print("\nper field: " + ", ".join(f"{k} {a}/{b}" for k, (a, b) in sorted(per_field.items())))
    if misses:
        print("\nmisses:")
        for goal, key, want, got in misses:
            print(f"  [{key}] want {want!r} got {got!r}\n      {goal}")
    (HERE / "results").mkdir(exist_ok=True)
    (HERE / "results" / f"parse_{args.engine}_{args.set}.json").write_text(json.dumps({
        "engine": args.engine, "set": args.set, "cases": n, "fields_checked": checked, "fields_correct": right, "questions_correct": q_right,
        "cases_fully_correct": cases_right, "errors_caught_by_question": caught, "silent_errors": silent,
        "median_latency_ms": round(sorted(latencies)[n // 2] * 1000), "tokens_in": tokens_in, "tokens_out": tokens_out,
        "per_field": per_field, "misses": [dict(goal=g, field=k, want=w, got=x) for g, k, w, x in misses]}, indent=2, default=str))


if __name__ == "__main__":
    main()
