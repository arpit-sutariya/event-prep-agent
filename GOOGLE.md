# Google Calendar and Gmail adapters (planned)

The sandbox implements two small interfaces in `eventprep/providers.py`. A Google adapter implements the same methods, so the workflow, the outbox and the tests don't change. This page records how each method maps to Google's APIs and where Google's behaviour differs from the sandbox.

## Calendar

| Method | Google Calendar API | Notes |
|---|---|---|
| `busy(emails, start, end)` | `freebusy.query` | Only returns busy intervals for people whose calendars are shared with the user. Anyone else is unknown, not free. The planner should treat them as "can't check" and say so, rather than assume they're free. |
| `create_event(key, ...)` | `events.insert` with `id` set from the key | Google allows client-chosen event IDs (base32hex characters a–v and 0–9, 5–1024 long). The action key would be hashed into that alphabet. Inserting an existing ID returns **409 Conflict**. The adapter treats that as "already created" and fetches the event. This is what makes booking idempotent. |
| `find_by_key(key)` | `events.get(id)` | 404 means not created. A cancelled event comes back with `status: cancelled`, so the adapter maps it the way the sandbox does. |
| `cancel_event(id)` | `events.delete` with `sendUpdates=all` | |
| `get_event(id)` | `events.get` | Used to detect when the main event moved. |
| change detection | `events.watch` (push notifications) or polling with `syncToken` | The sandbox calls `check_changes` whenever its clock moves. With Google, a push notification or a periodic incremental sync would trigger the same check. |

The re-check before booking stays a `freebusy.query` immediately before inserting. A gap remains between that check and the insert. It's short, and the watch step catches anything that lands in it.

## Gmail

| Method | Gmail API | Notes |
|---|---|---|
| `send(key, ...)` | `users.messages.send` with a raw MIME message | The adapter sets the `Message-ID` header itself, e.g. `<{hash(key)}@eventprep.local>`, so the message can be found again without the response. |
| `find_sent(key)` | `users.messages.list` with `q="rfc822msgid:<...>"` in `in:sent` | This is the reconcile step: before retrying an email whose outcome is unknown, search for it. |

**Why the guarantee is "zero duplicates in the tested scenarios", not "exactly once":**

- **Search can lag behind sending.** If the send succeeded but the message isn't searchable yet when the agent reconciles, the agent would retry and send twice. The adapter should wait before reconciling an `unknown` job (for example, a minute or more) and search twice before retrying. Even then this is "very unlikely", not "impossible".
- **Gmail may rewrite the Message-ID.** If that happens, a second marker (a custom `X-EventPrep-Key` header, or a unique token in the subject) gives the search something else to match. This has to be checked against the live API before relying on it.
- **Retries stop.** After two failed reconcile-and-retry rounds, the job should stop in a `needs_attention` state and show it in the UI, rather than keep sending.

## Auth and scopes

- **OAuth.** A desktop OAuth client, with the token stored locally (outside the repo) and refreshed by `google-auth`.
- **Scopes.**
  - `calendar.events` and `calendar.freebusy`
  - `gmail.send` and `gmail.readonly` (read-only is needed for the reconcile search)
  - the inbox reading for RAG would use `gmail.readonly` with a label or search filter, so the agent only reads messages the user points it at
- **Sandbox stays the default.** `PROVIDER=google` would switch adapters, and the demo and tests keep running on the sandbox.

## Testing the adapters

The same fault points apply, so the plan is:

1. Run the workflow tests against the Google adapter on a test account, with the HTTP layer wrapped to inject "crash after the request was sent" and "drop the response".
2. Run a small number of real end-to-end sends to a test inbox, to measure how long it takes before a sent message shows up in search. That measurement sets the reconcile delay.
