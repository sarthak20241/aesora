# Aesora assignment handoff

This is the historical handoff from the OAuth milestone. For the current project status and validation results, read the [README](../README.md) and [verification report](verification.md).

## Start here

Open the existing local `aesora` folder in Antigravity and read this file and [the sync architecture](architecture.md). The private GitHub repo currently contains the initial commit, `c340abb`. The OAuth callback, token refresh, file reorganization, and these docs are local working-tree changes. Continue from the same folder so those edits come with you.

Suggested first message in Antigravity:

> Read `docs/handoff.md` and `docs/architecture.md`, then inspect the existing code and Git status. Before editing, explain the next checkpoint in execution order. Tell me which component starts it, where each ID and token comes from, what gets saved, and how I can verify it. Give me time to ask questions before implementing. Work in small checkpoints. Keep explanations in chat and add code comments only when useful. Start with listing one signed-in user's owned calendars.

## Assignment goals

Build a FastAPI backend with PostgreSQL, SQLAlchemy, Alembic, and Google Calendar OAuth. The mandatory part is event CRUD with automatic two-way synchronization, including create, update, delete, and native recurring series. Recurrence covers daily, weekly, and monthly frequencies, a custom interval, and either a count or an end date. The brief lists multi-account support as a bonus. Our chosen onboarding flow discovers all calendars each connected account owns, with no calendar picker. The implementation and demo can be verified with one account and a dedicated test calendar first.

Submission still needs a reproducible setup, OAuth instructions, version-controlled migrations, an architecture and sync explanation including expected delay, API documentation, a credential-free `.env.example`, known limitations, and a demo video. The original assignment brief is `Backend Developer Assignment.docx` in the local repo root. It is ignored by Git.

## What works today

| Component | Code and verification |
| --- | --- |
| FastAPI and Swagger | [App entry point](../app/main.py) exposes `GET /health` and Swagger at `/docs`. |
| PostgreSQL and migrations | [Database engine](../app/db.py) uses async SQLAlchemy and psycopg. Local `aesora_dev` is at revision `0004`. `alembic check` found no schema drift. |
| Data model | [Models](../app/models.py) define `users`, `calendar_connections`, and `events`. A connection belongs to a user. An event belongs to a connection. The connection ID and Google event ID are unique together, separate from the event's local UUID. The model supports timed and all-day events and stores recurrence rules. |
| Google OAuth | [Router](../app/routers/google_oauth.py) sends the browser to Google and handles the callback. The callback verifies `state`, exchanges the code, verifies the ID token with Google's verifier, checks verified email and `nonce`, and upserts the user by Google's stable `sub` claim. The verifier runs on a worker thread because its certificate fetch uses synchronous HTTP. |
| Google credentials | [OAuth service](../app/services/google_oauth.py) stores the refresh token encrypted on the user profile and reuses it when Google issues a new access token. [Pydantic schemas](../app/schemas/google_oauth.py) validate Google's response payloads. A live sign-in returned `{"status":"authorized"}`. PostgreSQL contained one linked profile with an encrypted refresh token. A separate live refresh obtained a new Google access token from that saved credential. |

Google Cloud project `aesora-calendar` is configured. Calendar API is enabled, the consent app is External and in Testing, the personal Gmail used for the live test is an approved test user, and the web client is `Aesora Local Web`. Its registered callback is `http://127.0.0.1:8000/auth/google/callback`. The local `.env` contains the client ID, client secret, callback URL, database URL, and encryption key. Keep the credentials and the encryption key private. The existing ciphertext requires the same key to decrypt.

Calendar discovery, event fetching and persistence, the durable queue, Google watch channels, the webhook, and event CRUD are still planned. The OAuth callback saves Google authorization. App sessions and ownership checks for future user-facing routes still need implementation.

## How the planned sync works

1. **Sign in.** The OAuth callback saves the authorization on the user profile and schedules one account discovery job. Commit those two writes together so a restart can recover the job.
2. **Discover calendars.** A worker is a Python process running alongside FastAPI. It claims the discovery job, refreshes the user's access token, and calls Google's `calendarList.list`. Each owned calendar has an ID in the response. The worker saves the ID and our `user_id` together in `calendar_connections`, then schedules an initial event import for each new connection.
3. **Import events.** The worker reads the saved Google calendar ID and puts it in the URL sent to Google, `GET /calendar/v3/calendars/{calendarId}/events`. The access token goes in the `Authorization` header. With an empty sync token this fetches the first snapshot. Apply all pages and record the final `nextSyncToken` atomically in PostgreSQL.
4. **Sync changes.** Register an `events.watch` channel per calendar. An edit triggers Google's HTTPS webhook. The webhook identifies the calendar through the watch channel, records pending work in PostgreSQL, and wakes the worker. The worker fetches changes with the saved token, including deletions. A periodic reconciliation covers missed notifications. Account discovery can run on a slower schedule to pick up newly added calendars.
5. **Handle Aesora writes.** The future authenticated API will read from PostgreSQL and write through to Google. Record operations so a retry or crash between Google's response and the local commit can be recovered. Preserve ownership, stable event IDs, and native recurring series.

PostgreSQL stores which jobs are due, their progress, and retry state. An account discovery job answers **which calendars belong to this account**. A calendar sync job answers **what changed inside this one calendar**. For one account with three owned calendars, one discovery job schedules three independent event imports. The event sync token answers where to resume. The schedule answers when to try again. See [the detailed architecture](architecture.md) for worker claims, webhook timing, retries, renewals, and write recovery.

## Next checkpoints

| Order | Small change | Observable result |
| --- | --- | --- |
| 1 | Add `calendar.calendarlist.readonly` in Google Cloud and the OAuth request, keep the current `calendar.events.owned` permission, then reconnect the test account. Explain why the current refresh token alone cannot add a permission. Implement a narrow client for paginated `calendarList.list` using `minAccessRole=owner` and `showHidden=true`. | Run one live discovery call using stored authorization. Verify it returns owned calendar IDs and names without logging credentials or event contents. [Google Calendar list API](https://developers.google.com/workspace/calendar/api/v3/reference/calendarList/list) |
| 2 | Persist calendar connections and schedule discovery and initial event jobs. | Repeat discovery and verify it reuses connection rows. Each new connection gets one initial event import. |
| 3 | Implement the event reader and one complete inbound sync run. | Import existing events, then edit or delete one in Google and run again. Verify that rows update without duplicates and the sync token advances only on success. Cover all-day events and recurring series. |
| 4 | Add worker scheduling, retry, and restart recovery, followed by the webhook and watch renewal. | A live Google edit triggers a local update. A missed notification is picked up by reconciliation. An in-flight notification schedules another run. A live webhook needs a publicly reachable HTTPS endpoint. |
| 5 | Add authenticated CRUD, outbound write recovery, submission setup, and the demo. | Demonstrate both directions and native recurring series, including Google errors, duplicate requests, and a clean migration on a fresh database. |

## How I want to work

- Explain the flow before implementing it. Start with the people and components involved, then walk through the exact order. Name the caller, route or worker, Google endpoint, database table, and value that moves between them.
- Use examples I can follow, like one user with Work and Personal calendars, then show the minimal code for that checkpoint. Tell me what I can inspect in Swagger, PostgreSQL, Google Calendar, or the terminal.
- Keep a professional layer-first structure. In Spring Boot terms, a FastAPI router plays the controller role, services handle workflows, Pydantic schemas play the DTO role, and SQLAlchemy models map database tables. Introduce a repository when database queries need a clear shared home. Use consistent `snake_case` names such as `google_oauth.py` across layers.
- Keep the code readable enough for me to explain line by line in an interview. Put walkthroughs in chat. Use code comments when they explain a reason or invariant that the code cannot express clearly.
- Use real checks at each milestone. Tell me which results came from the live Google service and which came from simulated responses. Keep unfinished pieces explicit.

## Local run commands

From the repository root, with PostgreSQL running and the local `.env` available:

```bash
uv sync --locked
uv run --locked --env-file .env alembic upgrade head
uv run --locked --env-file .env alembic check
uv run --locked --env-file .env uvicorn app.main:app --host 127.0.0.1 --port 8000 --no-access-log
```

Open [Swagger](http://127.0.0.1:8000/docs) or start the full browser flow at [Google Connect](http://127.0.0.1:8000/auth/google/connect). Access logging is disabled in the command because the callback receives its authorization code in the query string. On another machine, use [`.env.example`](../.env.example) as the template and provide valid credentials locally. This Mac was set up with Homebrew PostgreSQL 17, database `aesora_dev`, and a Unix socket in `/tmp`.
