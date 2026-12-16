# Aesora Calendar API

FastAPI backend with PostgreSQL, SQLAlchemy, Alembic, and two-way Google Calendar synchronization (including timed, all-day, and native recurring event series).

[Download the live API demo video](docs/demo.mp4) · [Verification and submission checklist](docs/verification.md)

## Prerequisites

- Python 3.13 (`>=3.13,<3.14`) and [`uv`](https://docs.astral.sh/uv/)
- PostgreSQL 17 with an empty application database (for example, `createdb aesora_dev`). Alembic creates the tables.
- A Google Cloud project with the **Google Calendar API** enabled

## Setup

1. **Install dependencies:**
   ```bash
   uv sync --locked
   ```

2. **Create `.env` from `.env.example`:**
   ```bash
   cp .env.example .env
   ```
   Fill in:
   - `DATABASE_URL` (e.g. `postgresql+psycopg:///aesora_dev?host=/tmp`)
   - `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET`
   - `GOOGLE_REDIRECT_URI` (default `http://127.0.0.1:8000/auth/google/callback`)
   - `GOOGLE_TOKEN_ENCRYPTION_KEY` (generate with `uv run python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`)
   - `APP_SESSION_SECRET` (optional independent HMAC secret for session cookies/bearer tokens; if omitted, a domain-separated key is derived from `GOOGLE_TOKEN_ENCRYPTION_KEY`)
   - `GOOGLE_WEBHOOK_URL` (optional public HTTPS endpoint such as `https://<your-domain>/webhooks/google/calendar` for live Google push notifications)

3. **Start the API server and sync worker (two terminals).** The API startup script applies pending migrations before serving requests. Start the worker once the API is listening.
   ```bash
   sh scripts/start-api.sh
   ```
   ```bash
   uv run --locked --env-file .env python -m app.worker
   ```

## Google OAuth Setup

1. In Google Cloud Console, enable **Google Calendar API**.
2. Configure **OAuth consent screen / Google Auth Platform**:
   - Add scopes:
     - `openid`, `email`, `profile`
     - `https://www.googleapis.com/auth/calendar.events.owned`
     - `https://www.googleapis.com/auth/calendar.calendarlist.readonly`
   - While in **Testing** mode, add your test Gmail accounts under **Test users**.
3. Create a **Web application** OAuth client with authorized redirect URI `http://127.0.0.1:8000/auth/google/callback`.
4. Open `http://127.0.0.1:8000/auth/google/connect` in a browser to authorize and receive an `aesora_session` cookie.
5. In the same browser, open `http://127.0.0.1:8000/docs`. `GET /calendars` shows discovered calendars and their Aesora IDs. Use one of those IDs as `calendar_connection_id` when creating an event. Use `127.0.0.1` for both URLs so the browser sends the session cookie.

## Sync Architecture & Expected Delay

See [docs/architecture.md](docs/architecture.md) for the full design.

- **PostgreSQL durable queues (`account_discovery_jobs`, `calendar_sync_jobs`):**
  - OAuth login saves the encrypted refresh token and enqueues an account discovery job in one transaction.
  - The background worker (`app/worker.py`) listens via PostgreSQL `LISTEN` / `NOTIFY`, claims one due job at a time with `FOR UPDATE SKIP LOCKED` and a 60s lease, calls Google outside DB locks, and commits discovered `calendar_connections` or `events` + `sync_token` atomically.
- **Expected sync delay:**
  - **Aesora → Google → Aesora (outbound CRUD):** Immediate within the HTTP request (PostgreSQL commits only after Google confirms).
  - **Google → Aesora with public `GOOGLE_WEBHOOK_URL`:** A Google push schedules the worker immediately on delivery. End-to-end delay depends on Google delivery, the queue, and the event fetch. See the [Google push delivery limitations](https://developers.google.com/workspace/calendar/api/guides/push#special-considerations).
  - **Missed notifications or local mode:** Event reconciliation defaults to **15 minutes** (`CALENDAR_RECONCILE_SECONDS=900`). Calendar discovery repeats every **6 hours**. The video uses a 3-second event interval and shows a Google-side create and delete reaching Aesora in 2.4 and 3.2 seconds respectively.
- **Write safety & recovery:**
  - Outbound `POST` / `PATCH` / `DELETE` requests record an `outbound_operations` row before calling Google, use a per-calendar lease, reserve a stable `google_event_id` on creates, support `Idempotency-Key`, send `If-Match` ETag headers on updates/deletes (`409` on `412` conflict with refreshed event state), and are reconciled automatically by the worker if a crash occurs mid-write.

## API Documentation

Interactive OpenAPI docs are available at `http://127.0.0.1:8000/docs`.

- `GET /health` — Health check
- `GET /auth/google/connect` — Start Google OAuth consent flow
- `GET /auth/google/callback` — Exchange code, store encrypted refresh token, set `aesora_session` cookie, enqueue discovery
- `POST /webhooks/google/calendar` — Receive Google Calendar push notifications (`204`)
- `GET /calendars` — List signed-in user's owned calendar connections
- `GET /events` — List owned events (optional `calendar_connection_id`, `starts_after`, `ends_before`)
- `GET /events/{event_id}` — Get a single owned event
- `POST /events` — Create timed, all-day, or recurring event (`Idempotency-Key` supported)
- `PATCH /events/{event_id}` — Partial update with ETag `If-Match` check (`Idempotency-Key` supported)
- `DELETE /events/{event_id}` — Delete in Google with ETag `If-Match` check and soft-delete locally

Example `POST /events` body for a native series. Replace `calendar_connection_id` with an ID from `GET /calendars`.

```json
{
  "calendar_connection_id": "00000000-0000-0000-0000-000000000001",
  "title": "Demo review",
  "description": "A recurring review",
  "starts_at": "2027-01-15T10:00:00+05:30",
  "ends_at": "2027-01-15T10:30:00+05:30",
  "time_zone": "Asia/Kolkata",
  "recurrence": {"frequency": "WEEKLY", "interval": 2, "count": 3}
}
```

## Known Limitations

- **Calendar discovery:** Aesora syncs owned calendars. Shared and subscribed calendars are outside the current OAuth scope.
- **Google OAuth Testing mode:** Refresh tokens expire after 7 days until the Google Cloud consent app is published; expired/revoked grants pause the affected sync jobs until the user reconnects.
- **Public HTTPS webhook requirement:** Live push needs a publicly reachable HTTPS endpoint forwarding to `/webhooks/google/calendar`. The local demonstration uses scheduled reconciliation, and the test suite exercises webhook validation and queue behavior. Public Google webhook delivery needs a deployment check.
- **Recurring series exceptions:** Recurring series are stored as native master events (`RRULE`); editing or cancelling a single occurrence instance creates/updates a separate exception record keyed by Google's instance ID rather than expanding occurrences locally.
- **Zero-duration events:** The database check constraint requires `ends_at > starts_at` (or `ends_on > starts_on`), so zero-duration milestone events are rejected.

## Verification

Run `uv run --locked python -m unittest discover -s tests -v` for local tests. To include PostgreSQL integration tests, create a disposable database, apply `uv run --locked alembic upgrade head` with its `DATABASE_URL`, then set `AESORA_TEST_DATABASE_URL` to that same URL for the test command. Integration tests write synthetic rows and expect a clean test database.

Use a clean development database at the current head to check migration metadata with `uv run --locked --env-file .env alembic check`. See [verification details](docs/verification.md) for the live scenarios and settings.
