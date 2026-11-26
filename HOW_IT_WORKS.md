# How it works

## The workflow

```
understand ──► clarify (interrupt: questions) ──► understand
     │
     ▼
  propose ──► approve (interrupt: approval) ──► rejected
     ▲              │
     │              ▼
     │          execute ── a slot is no longer free ──► propose (new version, approval again)
     │              │
     │              ▼
     └─────────  watch (interrupt: waiting for a change) ──► finish
          conflict / event moved
```

It's a LangGraph `StateGraph` compiled with a `SqliteSaver` checkpointer. Each plan is its own thread (`thread_id = plan_id`).

**Pausing.** Questions, approval and watching are all `interrupt()`s. While a plan waits, nothing is held in memory: the paused state is a row in `checkpoints.db`. When the user acts, the server calls `graph.invoke(Command(resume=...))`.

**Durability.** Every invoke uses `durability="sync"`, so a step's result is on disk before the next step starts. With LangGraph's default (`"async"`), killing the process at the wrong moment lost an approval. The app was restarted with nothing pending, and the approved plan was never booked. This came up in the browser test with a real `os._exit(3)`.

**Two LangGraph rules shape the code:**

- **A resumed interrupt node runs again from the top.** So nothing with side effects sits before an `interrupt()`. The approve node does nothing except interrupt.
- **A node cut off by a crash also runs again from the top.** So `execute` must be safe to repeat (see below). On startup, `Runtime.recover()` finds threads that have a next step but no pending interrupt, which means they were cut off, and resumes them.

## Reading the goal

The understand step produces a `Request` (event, attendees, prep minutes and deadline, rehearsal details, reminder email details, agenda) and records where every field came from.

1. **Calendar.** The goal is matched against upcoming events on the user's calendar.
   - A shared client or project name, like *Larkfield* or *Brightwater*, is enough on its own. Those are words written with a capital letter mid-sentence in titles, documents or the goal.
   - Ordinary words like *review*, *planning* or *lunch* only count if the goal's day and time agree with the event. If the goal gives no day, a second clue has to agree, such as a person in the title.

   This rule came from the eval: "Quarterly planning on Friday at 10am" used to match the Larkfield quarterly review.
2. **Inbox (RAG).** Paragraphs are embedded with `BAAI/bge-small-en-v1.5` through fastembed and ranked by similarity. A document is used, in full, only if something specific ties it to this goal: a client or project name, two words of its title, or the calendar event already matched. Semantic similarity alone isn't enough, because embeddings rank another client's brief nearly as high.
3. **Parsing.** Each source is parsed into fields:
   - The rule parser handles dates, times, ranges, time zone words, durations, people, negations ("no rehearsal") and "me" (the sender of the paragraph).
   - Alternatively, Claude fills a forced `record_request` tool call. It returns days and wall-clock times as text, and code turns them into UTC. Unknown people, unknown event IDs, out-of-range numbers and citations to paragraphs that weren't retrieved are dropped.
4. **Precedence.** Your answers win, then the calendar, then your goal, then the brief, then defaults. If the goal or a brief gives a different time than the calendar, the agent asks which one is right. If there's no time, or a rehearsal or email has no attendees, it asks rather than guesses.

## Planning (code, not a model)

- **Working hours.** Each person has their own, in their own time zone. Times are computed with `zoneinfo`, so DST weeks work, and the simulator covers all four 2026 clock changes.
- **Grid.** Slots sit on a 15-minute grid.
- **Prep.** Blocks of 45 to 120 minutes, spread over the business days before the deadline: the brief's "draft by Wednesday EOD", otherwise the event itself.
- **Rehearsal.** Placed on the requested day, otherwise the business day before the event, when every participant is free and inside their hours. If no slot works, it falls back to an earlier day and says so in a warning. If no shared hours exist at all (9 to 5 in Los Angeles and 9 to 5 in London never overlap), nothing is booked and the plan says why.
- **Email.** Scheduled `lead` hours before the event, then moved into the sender's working hours. The body shows the event time in each recipient's own time zone.
- **Warnings.** Shown when the event falls outside 8 AM to 7 PM for any attendee (for example, "10 PM GMT for Hannah").
- **Replanning.** Blocks the change didn't touch are kept. Only missing prep minutes are topped up, and broken items are placed again. The new proposal shows a diff and why it was made.

## Executing safely

**Action keys.** Every action has a key `plan_id:v{version}:{kind}:{n}`. The key is the idempotency key for the calendar and the message ID for the email.

`execute` does the following, in order:

1. **Re-check.** Each block that isn't booked yet is checked against the live calendar, ignoring the plan's own events. If any slot is taken, the approval is stale: it's audited, and the plan goes back to `propose` for a new version that needs a new approval.
2. **Book.** Each block is created only if `find_by_key` finds nothing. Creation by key is idempotent anyway, so a crash between create and record is harmless.
3. **Schedule jobs.** The email and the reminders go into the outbox. The `action_key` column is `UNIQUE`, so a repeated step doesn't add a second job.
4. **Cancel superseded actions.** Calendar events and jobs from the previous version that aren't in the new one are cancelled. An email already sent can't be cancelled, and the plan says so.

### The email outbox

```
scheduled ──(commit)──► sending ──► sent
                           │
             crash / lost response
                           ▼
                     sending / unknown ──► reconcile: find_sent(key)?
                                               ├─ yes ► sent (reconciled)
                                               └─ no  ► scheduled (retry)
```

The job is marked `sending` and committed before the mail call. Reconciliation runs at startup and before every tick. With reconciliation turned off (the simulator's ablation), the same failures produce 175 duplicate emails in 300 runs.

## Watching

After execution the plan waits in `watch`. Every time the sandbox clock moves, and after sandbox changes, `check_changes` compares each live plan with the calendar:

- **The main event moved:** replan everything around the new time.
- **A meeting overlaps a future block:** replan that block.
- **The event is over:** finish.

## Fault injection

`providers.queue_fault()` arms one of four faults:

- `crash_after_event_created`
- `crash_before_email_sent`
- `crash_after_email_accepted`
- `lose_email_response`

In tests and the simulator, a crash raises `SimulatedCrash`. It's a `BaseException`, so no `except Exception` can swallow it, and the harness builds a new `Runtime` on the same databases. In the web app, a crash calls `os._exit(3)`, and `run.py` restarts the server.

## Data

`runtime/app.db` (SQLite, WAL) holds:

- the sandbox's `people`, `events`, `sent_mail` and `documents`
- `plans`
- the outbox (`jobs`, `notifications`)
- `audit` (every decision, booking, send, reconcile and change, in sandbox time)
- `settings` (sandbox clock, queued faults)

`runtime/checkpoints.db` is LangGraph's checkpointer.
