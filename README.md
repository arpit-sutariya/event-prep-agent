# Event Prep Agent

Type one goal, like *"I have a client presentation with Larkfield on Friday. Schedule prep time, set up a rehearsal, remind me to finish the slides, and prepare a reminder email for the attendees."* The agent reads your calendar and inbox, asks about anything missing, and proposes a plan: prep blocks, one rehearsal, and a reminder email scheduled for the right moment. Nothing is booked or sent until you approve. After that it keeps watching. If a meeting lands on a block or the event moves, it proposes a revised plan and asks again.

What it's built to show is reliability. Workflow state lives in a database, so a plan survives a server crash at any step. Calendar changes are re-checked right before booking, and an email whose outcome is unknown is never blindly resent.

![Demo: describe an event in the chat, approve the plan, then open the Schedule panel](docs/demo.gif)

The whole app is a chat. Describe the event, answer any questions, and reply "yes" to book the plan. The **Schedule** button opens a panel with what's coming up, the week's calendar, every plan's details, and the inbox the agent reads.

## The demo, in four steps

Everything runs against a sandbox calendar and mailbox (a sample week for Alex, with four colleagues and clients in three time zones). The sandbox controls live at the bottom of the **Schedule** panel: a clock you can move forward, and a **Simulate** menu for breaking things on purpose.

1. **Generate and approve a plan.** The plan cites where each fact came from: the calendar for the time, Daniel's brief for "4 hours of prep" and "45-minute dry run on Thursday with Priya and me". It also warns that 2 PM Pacific is 10 PM for Hannah in London.
2. **Restart the server, then resume.** *Simulate → Restart server now* kills the process. `run.py` starts it again, and the plan is still waiting for your approval, exactly as it was.
3. **Add a conflict.** A meeting is booked over the rehearsal. The agent notices, proposes moving only the rehearsal (Thursday 9:45 to Wednesday 11:00), and shows the diff. You approve the revision.
4. **Advance time.** *Next ›* jumps the clock. The "finish the slides" reminder fires on Wednesday, and the client email goes out on Thursday at 2 PM. The chat announces each one, and the **Up next** tab shows the email was sent once.

| Restart, then approve | Conflict: revised plan with a diff | Email sent on schedule |
|---|---|---|
| ![](docs/screenshots/2-approved-after-restart.png) | ![](docs/screenshots/3-conflict-revised-plan.png) | ![](docs/screenshots/4-reminder-sent.png) |

The *Simulate* menu also has: a crash right after a calendar event is created, a crash right after the mail server accepts the email, a lost email response, and moving the event to another day ([screenshot](docs/screenshots/5-crash-recovery.png)).

## Run it

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python run.py            # http://localhost:8000
```

The first plan downloads a small embedding model (bge-small, about 65 MB) for searching the inbox. No API key is needed. With `ANTHROPIC_API_KEY` set (see `.env.example`), Claude reads the goal instead of the rule parser. Either way, every time calculation is done in code.

```bash
pytest -q                          # 39 tests
python -m eval.simulate            # reliability simulator, 300 randomized runs per variant
python -m eval.parse_eval --set heldout   # reading accuracy on goals the parser wasn't tuned on
```

## What's guaranteed, and what isn't

**Calendar: no duplicate events and no stale bookings.** Each planned block has a stable key (`plan:version:kind:n`), and creating an event with a key that already exists returns the existing event. Google Calendar supports this through client-chosen event IDs. So a crash halfway through booking resumes without double-booking. Right before booking, every slot is checked against the live calendar. If anything changed since you approved, the approval is marked stale and you get a new proposal. Nothing is booked from an approval of a plan that no longer fits.

**Email: zero duplicates in every failure scenario tested. Not exactly-once delivery.** Sending email isn't idempotent: Gmail delivers twice if you send twice. So the outbox is a small state machine:

- The job is marked `sending` and committed before calling the mail server.
- If the process dies or the response is lost, the job stays `sending` or `unknown`.
- Before any retry, the agent searches sent mail for the message's own ID. If found, it records `sent (reconciled)`. If not found, it retries.

The remaining gap is honest: if the provider accepted the message but it isn't searchable yet when the agent looks, a retry could duplicate it. The real Gmail adapter would need a delay before reconciling, or a second search (see [GOOGLE.md](GOOGLE.md)).

**Workflow state survives restarts.** The LangGraph graph uses a SQLite checkpointer with `durability="sync"`. The default (`async`) lost an approval when the process was killed mid-step, and this project found that with a real `os._exit` crash. On startup the app resumes any step that was cut off. Steps with side effects are written to be safe to re-run.

## Measured

**Reliability simulator** ([`eval/simulate.py`](eval/simulate.py)). The simulator builds 300 random worlds:

- time zones in Los Angeles, Chicago, New York and London, including all four 2026 clock-change weeks
- random busy calendars
- random crashes after booking, before sending, and after the mail server accepts the email
- lost email responses
- meetings booked between proposal and approval (stale approvals)
- meetings booked over live blocks
- events moved to another day

Each run drives the real workflow, restarting the runtime after every crash. Independent code then checks the final calendar and mailbox. The same seeds run three times: once with the full system, and once each with one safety mechanism switched off.

| Problem, counted over 300 runs | Full system | No re-check before booking | No reconcile before email retry |
|---|---:|---:|---:|
| Booked over a conflicting meeting | **0** | 83 | 0 |
| Still double-booked at the end | **0** | 39 | 0 |
| Duplicate emails | **0** | 0 | 175 |
| Duplicate calendar events | **0** | 0 | 0 |
| Blocks outside someone's working hours | **0** | 0 | 0 |
| Prep after its deadline / rehearsal after the event | **0** | 0 | 0 |
| Emails not sent, sent late, or reminders missed | **0** | 0 | 0 |

The runs included 292 crashes (183 runs had at least one), 98 lost responses, 83 stale approvals, 90 conflicts after booking, and 66 moved events. 179 runs spanned a clock change. Every plan finished.

**Reading the goal** ([`eval/parse_eval.py`](eval/parse_eval.py)). Hand-labelled goals are checked field by field: event, time, prep, rehearsal, recipients, deadline, and whether the agent asks a question.

| Rule parser | Fields correct | Goals fully correct | Ask / don't-ask correct | Silent errors |
|---|---:|---:|---:|---:|
| Dev set, 30 goals (first run, before tuning) | 71/112 (63%) | 6/30 | 12/30 | 13 |
| Dev set, 30 goals (after tuning on it) | 112/112 | 30/30 | 30/30 | 0 |
| **Held-out set, 20 goals (written after tuning, run once)** | **51/63 (81%)** | **12/20** | **18/20** | **9** |

The held-out row is the real number. The parser's misses there are phrasings it doesn't know: "Chicago time", "20 minutes is enough", "the day before", "a 15-minute check-in", and "Send *them* a reminder". A "silent" error is a wrong field the agent would have planned with, without asking. Even then you still see every value, and its source, before approving. Claude through the same eval hasn't been measured yet: run `python -m eval.parse_eval --engine claude --set heldout` with a key.

The first eval run found real bugs, fixed on the dev set:

- One client's brief leaked into unrelated meetings.
- Ordinary words like "planning" and "lunch" matched the wrong calendar event.
- "No rehearsal" was read as yes.

## How it's built

- **LangGraph workflow:** understand → ask → propose → wait for approval → re-check and execute → watch → replan. Approval and questions are `interrupt()`s, and the state is checkpointed to SQLite.
- **Reading (RAG):** inbox paragraphs are embedded with bge-small. A document is only used if something specific ties it to the goal (a client name, its title, or the matched calendar event). Every field records its source, so the UI can cite the paragraph. Precedence is: your answers > calendar > your goal > the brief > defaults. When sources disagree, the agent asks.
- **Planning is plain code:** each person's working hours in their own time zone (zoneinfo, DST-safe), a 15-minute grid, prep spread over the days before the deadline, the rehearsal on the requested day with a fallback and a warning, and the email moved into the sender's working hours. Replanning keeps every block the change didn't touch.
- **Integrations behind an interface:** `Calendar` and `Mail` protocols. The sandbox implements them on SQLite with the same semantics that matter for reliability: idempotent event creation by key, non-idempotent send, and find-sent-by-ID. [GOOGLE.md](GOOGLE.md) maps each method to Google Calendar and Gmail.

More detail is in [HOW_IT_WORKS.md](HOW_IT_WORKS.md).

## Project layout

```
eventprep/   understand.py (goal + inbox + calendar -> request), claude_parse.py, planner.py,
             workflow.py (LangGraph), runtime.py, jobs.py (outbox), providers.py (sandbox), db.py, seed.py
app/         FastAPI + a single-page dashboard
eval/        simulate.py, parse_eval.py, labelled goals, results/
tests/       planner, reading, Claude path (fake client), workflow and crash recovery, API, simulator
run.py       starts the server and restarts it after a crash
```

## Not done yet

- Google Calendar and Gmail adapters. The design is in [GOOGLE.md](GOOGLE.md).
- Measuring Claude on the reading eval.
- Single user, single process. The outbox worker and the web server share one lock.

MIT licensed.
