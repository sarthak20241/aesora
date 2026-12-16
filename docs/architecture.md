# Aesora Calendar sync architecture

Google Calendar push notifications trigger near-real-time sync. PostgreSQL holds the durable work queue and the last successful sync position. A periodic reconciliation run covers missed notifications and temporary outages.

## System diagram

```mermaid
flowchart LR
    User[User or API client] -->|Connect Google| API[FastAPI]
    User -->|Event reads and writes| API
    Google[Google Calendar] -->|Change notification| Webhook[FastAPI HTTPS webhook]

    subgraph DB[PostgreSQL]
        Connections[Calendar connections and sync tokens]
        Discovery[Account discovery jobs]
        Watches[Google watch channels]
        Queue[Calendar sync jobs]
        Events[Local events]
        Operations[Outbound operation records]
    end

    API -->|Save authorization and schedule discovery| Discovery
    Worker -->|Claim account discovery jobs| Discovery
    Worker -->|List owned calendars| Google
    Worker -->|Save calendar ownership| Connections
    Worker -->|Schedule initial event imports| Queue
    API -->|Read local events| Events
    API -->|Record edit before sending it| Operations
    API -->|Create, update, or delete events| Google
    API -->|Save confirmed event change| Events
    Webhook -->|Verify channel and token| Watches
    Webhook -->|Mark calendar due| Queue
    Queue -->|Wake workers after commit| Worker[Sync worker process]
    Worker -->|Claim pending or scheduled jobs| Queue
    Worker -->|Register and renew watches| Google
    Worker -->|Record watch details| Watches
    Worker -->|Fetch changes since saved token| Google
    Worker -->|Commit events and the new sync position| Events
    Worker -->|Read or advance sync token| Connections
    Worker -->|Recover unfinished writes| Operations
```

FastAPI handles HTTP requests. A separate worker process runs independently of incoming requests and can restart without losing queued work. PostgreSQL is the queue. `LISTEN` and `NOTIFY` wake workers after commit. Workers also scan the durable queue at startup, when reconnecting to PostgreSQL, and on a timer. [PostgreSQL notifications](https://www.postgresql.org/docs/current/sql-notify.html)

## Database schema

| Table | Responsibility |
| --- | --- |
| `users` | Aesora profile, stable Google account subject, and encrypted refresh token. |
| `calendar_connections` | One row per user and Google calendar ID. Holds calendar metadata and the current event sync token. |
| `events` | Local event UUID, Google event ID, event fields, recurrence rules, ETag, and deletion timestamp. The calendar connection and Google event ID are unique together. |
| `account_discovery_jobs` | One durable job per user, including requested and completed versions, retry state, and the worker's lease. |
| `calendar_sync_jobs` | One durable job per calendar connection. Its requested version records new work even while another version is in progress. |
| `watch_channels` | Google channel ID, verification token, resource ID, state, and expiration. Channels can overlap during renewal. |
| `outbound_operations` | Durable Google write requests, reserved Google event IDs, optional idempotency keys, and recorded outcomes. |

The [SQLAlchemy models](../app/models.py) define the columns and relationships. [Alembic migrations](../migrations/versions) build or upgrade the schema in order.

## Google to Aesora

1. **Discover calendars.** After OAuth, commit the user's authorization and an account discovery job together. The worker calls `calendarList.list` with `minAccessRole=owner`, includes hidden owned calendars, and follows every page. Upsert each owned calendar connection and make a first event import due for each new connection. Run discovery periodically on a slower schedule to pick up newly created calendars. Add the `calendar.calendarlist.readonly` scope and ask existing users to reconnect once it is enabled. [Google calendar list API](https://developers.google.com/workspace/calendar/api/v3/reference/calendarList/list)
2. **Watch a calendar.** Register an `events.watch` channel per connection and keep its channel ID, verification token, resource ID, and expiry. Create the pending channel record before calling Google because the first notification can arrive before the watch response. [Google push notification lifecycle](https://developers.google.com/workspace/calendar/api/guides/push)
3. **Accept a notification.** Google sends an HTTPS `POST` with headers and an empty body. The webhook looks up the channel and validates its verification token and resource ID. While registration is pending, it can validate the channel ID and token and record the need to sync while registration completes. It marks the calendar's job pending, signals the worker in the same transaction, and returns `204` after commit. [Google notification format](https://developers.google.com/workspace/calendar/api/guides/push#receive-notifications)
4. **Claim the job.** A worker takes a short transaction to claim a due row using `FOR UPDATE SKIP LOCKED` and records a lease with a unique claim ID. It releases the database lock before calling Google. If a worker exits, the lease expires and another worker can reclaim the job. Before committing results, the worker checks that it still holds the claim. [PostgreSQL row locking](https://www.postgresql.org/docs/current/sql-select.html#SQL-FOR-UPDATE-SHARE)
5. **Fetch and apply changes.** The worker reads the calendar ID and current sync token from the connection. It calls `events.list` through every page. The first run imports the calendar. Later runs fetch changes and deletions since the last successful run. Apply the event changes, save the replacement sync token from the final page, and mark the job's claimed work complete in one transaction. Event rows are keyed by the calendar connection and Google event ID, so a retry can update the same rows. [Google incremental synchronization](https://developers.google.com/workspace/calendar/api/guides/sync)
6. **Recover and reconcile.** Keep the previous sync token on a transient failure and retry with capped exponential backoff. Pause the connection and surface a reconnect state if Google revokes authorization. If the event list returns `410 Gone`, complete a new full import and reconcile it against existing rows while preserving local IDs. Renew watch channels before expiry and run periodic reconciliation even when notifications are quiet. [Google sync token recovery](https://developers.google.com/workspace/calendar/api/guides/sync) · [Google watch expiry and delivery](https://developers.google.com/workspace/calendar/api/guides/push)

## How the queue avoids lost work

Use one `calendar_sync_jobs` row per calendar connection. Keep a requested version, completed version, reconciliation time, retry time, and lease. A job is eligible when there is pending work or reconciliation is due, the retry delay has elapsed, and no worker holds a valid lease.

Each accepted webhook increments the requested version. For example, a worker claims version **12**. A webhook arrives while it is reading Google and increments the requested version to **13**. On success, the worker marks version **12** complete. Version **13** remains pending, so the worker checks Google again. Several notifications that arrive before a claim can share one run. An extra run with an empty change list is safe.

## Aesora to Google

`GET /events` reads PostgreSQL through the caller's calendar ownership. Create, update, and delete requests record a durable operation and call Google within the request. A successful API response means Google confirmed the change and PostgreSQL committed the resulting state. There is a separate recovery path for incomplete writes because a Google API call and a PostgreSQL commit cannot share a transaction.

For creates, reserve a stable Google event ID before calling Google and reuse it on retry. Use a client idempotency key tied to the caller and request so a repeated call can return the recorded result. If the Google response is lost, check for the reserved event ID before retrying. When Google succeeds but the local commit fails, recover from the operation record using Google's current state. Preserve recurring series as Google series and store their recurrence rules. [Google event IDs and recurrence](https://developers.google.com/workspace/calendar/api/v3/reference/events)

Use the same per-calendar lease for inbound sync and outbound writes to prevent an older sync snapshot from replacing a newer local write. Send Google's event ETag with `If-Match` on updates and deletes. If Google returns `412`, refresh the event and report a conflict so the caller can review the newer state. [Google conditional modifications](https://developers.google.com/workspace/calendar/api/guides/version-resources#conditional_modification)

## Build and verify in this order

1. Add the calendar list scope, reconnect a test user, and verify that the backend can list their owned calendars using the stored authorization.
2. Persist discovered calendar connections and schedule a first event import for each new connection. Verify repeat discovery reuses the existing connections.
3. Implement first import, incremental reads, deletions, recurring series, and atomic event and token commits.
4. Add worker leases, retry handling, and periodic reconciliation. Verify restart recovery and a webhook signal arriving during a run.
5. Add the public HTTPS webhook, registration, and channel renewal. Measure the delay from a live Google edit to a local update and verify recovery when a notification is missed.
6. Implement authenticated event CRUD and write recovery. Verify duplicate requests, ownership checks, token revocation, and recovery after a partial write.

The API scopes user-facing calendar and event routes to the signed-in user. The worker logs job IDs, retry counts, and processing latency. For a deployed environment, monitor job age, recurring failures, and watches nearing expiry. See [verification](verification.md) for the live Google run and the scope of webhook testing.
