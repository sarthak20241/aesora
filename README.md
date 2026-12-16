# Aesora Calendar API

FastAPI backend with PostgreSQL, SQLAlchemy, Alembic, and two-way Google Calendar synchronization (including timed, all-day, and native recurring event series).

## Prerequisites

- Python 3.13 (`>=3.13,<3.14`) and [`uv`](https://docs.astral.sh/uv/)
- PostgreSQL 17 (running locally or accessible via `DATABASE_URL`)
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

3. **Run database migrations:**
   ```bash
   uv run --locked --env-file .env alembic upgrade head
   uv run --locked --env-file .env alembic check
   ```

4. **Start the API server and sync worker (two terminals):**
   ```bash
   uv run --locked --env-file .env uvicorn app.main:app --host 127.0.0.1 --port 8000 --no-access-log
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

## Sync Architecture & Expected Delay

See [docs/architecture.md](docs/architecture.md) for the full design.

- **PostgreSQL durable queues (`account_discovery_jobs`, `calendar_sync_jobs`):**
  - OAuth login saves the encrypted refresh token and enqueues an account discovery job in one transaction.
  - The background worker (`app/worker.py`) listens via PostgreSQL `LISTEN` / `NOTIFY`, claims one due job at a time with `FOR UPDATE SKIP LOCKED` and a 60s lease, calls Google outside DB locks, and commits discovered `calendar_connections` or `events` + `sync_token` atomically.
- **Expected sync delay:**
  - **Aesora → Google → Aesora (outbound CRUD):** Immediate within the HTTP request (PostgreSQL commits only after Google confirms).
  - **Google → Aesora with public `GOOGLE_WEBHOOK_URL`:** Near-real-time (typically 1–3 seconds: Google push `POST /webhooks/google/calendar` → `NOTIFY calendar_sync_due` → worker incremental `events.list`).
  - **Missed notifications / local mode without HTTPS webhook:** Covered by periodic worker reconciliation every **15 minutes** for events and every **6 hours** for calendar discovery.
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

## Known Limitations

- **Google OAuth Testing mode:** Refresh tokens expire after 7 days until the Google Cloud consent app is published; expired/revoked grants pause the affected sync jobs until the user reconnects.
- **Public HTTPS webhook requirement:** Live Google push notifications require `GOOGLE_WEBHOOK_URL` to point to a publicly reachable HTTPS tunnel/domain forwarding to `/webhooks/google/calendar`; without it, inbound changes rely on 15-minute reconciliation.
- **Recurring series exceptions:** Recurring series are stored as native master events (`RRULE`); editing or cancelling a single occurrence instance creates/updates a separate exception record keyed by Google's instance ID rather than expanding occurrences locally.
- **Zero-duration events:** The database check constraint requires `ends_at > starts_at` (or `ends_on > starts_on`), so zero-duration milestone events are rejected.
