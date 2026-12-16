# Assignment verification

[Download the silent demonstration](demo.mp4). The video shows live HTTP requests and responses against the dedicated **Aesora Demo** Google Calendar. The API and worker ran as separate processes on a local PostgreSQL database. Only the disposable demo events were changed.

## Live Google Calendar check

| Scenario | Observed result |
| --- | --- |
| OAuth and owned-calendar discovery | Google accepted the stored refresh credential. The worker discovered Aesora Demo, imported its initial snapshot, and saved the first sync token. |
| Aesora creates and deletes a regular event | A single event created through the REST API was visible in Google without a recurrence rule. Deleting it through Aesora returned `204`. |
| Aesora creates a recurring event | `POST /events` returned `201`. Google returned the weekly rule with an interval of two and three occurrences. Replaying the request returned the same Aesora event ID. |
| Aesora changes and deletes the series | Google confirmed the edited title and time zone and retained the recurrence rule. Deleting the series returned `204`, then Aesora returned `404` for its local event ID. |
| Google creates, updates, and deletes an all-day event | The Aesora read endpoints reflected all three changes with `CALENDAR_RECONCILE_SECONDS=3`. The recorded run shows 2.4 s for creation and 3.2 s for deletion. No Aesora sync endpoint was called. |
| Google creates and edits a series across a worker restart | The initial series import kept the daily recurrence rule. A Google edit made while the worker was stopped appeared in Aesora after it restarted. |
| PostgreSQL preserves identity | The imported event kept one local row through updates and deletion. The calendar retained an incremental sync token. |

The default catch-up interval is 15 minutes. The live demo used short-interval reconciliation and made no public webhook deployment. The automated tests cover notification authentication and preserving a notification that arrives during an active sync.

## Automated and migration checks

- Eight tests passed against a disposable PostgreSQL database. They cover request validation, recurrence conversion, expired Google sync cursors, rate limits, owner-scoped discovery, duplicate and deleted events, notifications during a worker claim, and outbound recovery after a lost Google response.
- Applied migrations to a disposable PostgreSQL database, inserted a calendar at revision `0009`, and upgraded to `0010`. The existing calendar survived and `alembic check` reported no schema drift.
- See the [README](../README.md) for the startup and test commands, and the [architecture](architecture.md) for the queue and data-flow decisions.

## Submission materials

- Source, Alembic migrations, and the credential-free `.env.example` are in the repository.
- The [README](../README.md) documents installation, OAuth setup, API access, timing, and limitations. Swagger is available at `/docs`.
- The [architecture](architecture.md) describes calendar discovery, the database schema, both sync directions, and retry behavior.
- Attach `docs/demo.mp4` and provide repository access to the intended reviewers before submitting.
