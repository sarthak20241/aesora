from datetime import datetime
from uuid import UUID

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from app.models import CalendarConnection, Event, User
from app.schemas.events import EventResponse
from app.schemas.google_events import GoogleCalendarEvent


async def get_calendar_sync_target(
    connection: AsyncConnection, calendar_connection_id: UUID
) -> tuple[UUID, str, str | None, str | None] | None:
    statement = (
        select(
            CalendarConnection.id,
            CalendarConnection.google_calendar_id,
            CalendarConnection.sync_token,
            User.google_refresh_token_encrypted,
        )
        .join(User, CalendarConnection.user_id == User.id)
        .where(CalendarConnection.id == calendar_connection_id)
    )
    row = (await connection.execute(statement)).one_or_none()
    if row is None:
        return None
    return row[0], row[1], row[2], row[3]


def _event_row_values(
    calendar_connection_id: UUID, event: GoogleCalendarEvent
) -> dict[str, object]:
    if event.start is None or event.end is None:
        raise ValueError(f"Event {event.id} is missing start or end")

    time_zone = event.start.time_zone or event.end.time_zone
    base = {
        "calendar_connection_id": calendar_connection_id,
        "google_event_id": event.id,
        "etag": event.etag,
        "title": event.summary,
        "description": event.description,
        "location": event.location,
        "time_zone": time_zone,
        "recurrence": event.recurrence,
        "deleted_at": None,
    }

    if event.start.date_time is not None and event.end.date_time is not None:
        if event.end.date_time <= event.start.date_time:
            raise ValueError(f"Event {event.id} has end <= start")
        return {
            **base,
            "starts_at": event.start.date_time,
            "ends_at": event.end.date_time,
            "starts_on": None,
            "ends_on": None,
        }

    if event.start.date_only is not None and event.end.date_only is not None:
        if event.end.date_only <= event.start.date_only:
            raise ValueError(f"All-day event {event.id} has end <= start")
        return {
            **base,
            "starts_at": None,
            "ends_at": None,
            "starts_on": event.start.date_only,
            "ends_on": event.end.date_only,
        }

    raise ValueError(f"Event {event.id} has mixed or empty start/end bounds")


def _event_upsert_statement(values: dict[str, object] | list[dict[str, object]]):
    statement = insert(Event).values(values)
    return statement.on_conflict_do_update(
        constraint="uq_events_calendar_google_id",
        set_={
            "etag": statement.excluded.etag,
            "title": statement.excluded.title,
            "description": statement.excluded.description,
            "location": statement.excluded.location,
            "starts_at": statement.excluded.starts_at,
            "ends_at": statement.excluded.ends_at,
            "starts_on": statement.excluded.starts_on,
            "ends_on": statement.excluded.ends_on,
            "time_zone": statement.excluded.time_zone,
            "recurrence": statement.excluded.recurrence,
            "deleted_at": None,
        },
    )


async def apply_google_events_sync(
    connection: AsyncConnection,
    *,
    calendar_connection_id: UUID,
    events: list[GoogleCalendarEvent],
    next_sync_token: str,
    full_sync: bool,
) -> tuple[int, int]:
    events_by_id = {event.id: event for event in events}
    active_rows: list[dict[str, object]] = []
    cancelled_ids: list[str] = []

    for event in events_by_id.values():
        if event.is_cancelled:
            cancelled_ids.append(event.id)
        else:
            active_rows.append(_event_row_values(calendar_connection_id, event))

    if active_rows:
        await connection.execute(_event_upsert_statement(active_rows))

    deleted_count = 0
    if cancelled_ids:
        delete_stmt = (
            update(Event)
            .where(
                Event.calendar_connection_id == calendar_connection_id,
                Event.google_event_id.in_(cancelled_ids),
                Event.deleted_at.is_(None),
            )
            .values(deleted_at=func.now())
        )
        deleted_count += (await connection.execute(delete_stmt)).rowcount or 0

    if full_sync:
        active_ids = [row["google_event_id"] for row in active_rows]
        reconcile_stmt = update(Event).where(
            Event.calendar_connection_id == calendar_connection_id,
            Event.deleted_at.is_(None),
        )
        if active_ids:
            reconcile_stmt = reconcile_stmt.where(Event.google_event_id.not_in(active_ids))
        reconcile_stmt = reconcile_stmt.values(deleted_at=func.now())
        deleted_count += (await connection.execute(reconcile_stmt)).rowcount or 0

    await connection.execute(
        update(CalendarConnection)
        .where(CalendarConnection.id == calendar_connection_id)
        .values(sync_token=next_sync_token)
    )
    return len(active_rows), deleted_count


async def list_user_calendars(
    connection: AsyncConnection, user_id: UUID
) -> list[tuple[UUID, str, str, str | None, bool, bool]]:
    statement = (
        select(
            CalendarConnection.id,
            CalendarConnection.google_calendar_id,
            CalendarConnection.title,
            CalendarConnection.time_zone,
            CalendarConnection.is_primary,
            CalendarConnection.sync_token.is_not(None),
        )
        .where(CalendarConnection.user_id == user_id)
        .order_by(CalendarConnection.is_primary.desc(), CalendarConnection.title.asc())
    )
    return [(r[0], r[1], r[2], r[3], r[4], r[5]) for r in (await connection.execute(statement)).all()]


async def get_owned_calendar_credentials(
    connection: AsyncConnection, *, user_id: UUID, calendar_connection_id: UUID
) -> tuple[UUID, str, str | None, str | None] | None:
    statement = (
        select(
            CalendarConnection.id,
            CalendarConnection.google_calendar_id,
            CalendarConnection.time_zone,
            User.google_refresh_token_encrypted,
        )
        .join(User, CalendarConnection.user_id == User.id)
        .where(
            CalendarConnection.id == calendar_connection_id,
            CalendarConnection.user_id == user_id,
        )
    )
    row = (await connection.execute(statement)).one_or_none()
    if row is None:
        return None
    return row[0], row[1], row[2], row[3]


async def list_user_events(
    connection: AsyncConnection,
    *,
    user_id: UUID,
    calendar_connection_id: UUID | None = None,
    starts_after: datetime | None = None,
    ends_before: datetime | None = None,
) -> list[EventResponse]:
    filters = [CalendarConnection.user_id == user_id, Event.deleted_at.is_(None)]
    if calendar_connection_id is not None:
        filters.append(Event.calendar_connection_id == calendar_connection_id)
    if starts_after is not None:
        filters.append(
            or_(
                Event.ends_at > starts_after,
                Event.ends_on > starts_after.date(),
            )
        )
    if ends_before is not None:
        filters.append(
            or_(
                Event.starts_at < ends_before,
                Event.starts_on < ends_before.date(),
            )
        )

    statement = (
        select(*Event.__table__.c)
        .join(CalendarConnection, Event.calendar_connection_id == CalendarConnection.id)
        .where(and_(*filters))
        .order_by(Event.starts_at.asc().nulls_last(), Event.starts_on.asc().nulls_last())
    )
    rows = (await connection.execute(statement)).mappings().all()
    return [EventResponse.model_validate(dict(row)) for row in rows]


async def get_owned_event(
    connection: AsyncConnection, *, user_id: UUID, event_id: UUID
) -> tuple[EventResponse, str, str | None, str | None] | None:
    statement = (
        select(
            *Event.__table__.c,
            CalendarConnection.google_calendar_id.label("_google_calendar_id"),
            CalendarConnection.time_zone.label("_calendar_time_zone"),
            User.google_refresh_token_encrypted.label("_encrypted_refresh_token"),
        )
        .join(CalendarConnection, Event.calendar_connection_id == CalendarConnection.id)
        .join(User, CalendarConnection.user_id == User.id)
        .where(
            Event.id == event_id,
            CalendarConnection.user_id == user_id,
            Event.deleted_at.is_(None),
        )
    )
    row = (await connection.execute(statement)).mappings().one_or_none()
    if row is None:
        return None
    data = dict(row)
    google_calendar_id = data.pop("_google_calendar_id")
    calendar_time_zone = data.pop("_calendar_time_zone")
    encrypted_refresh_token = data.pop("_encrypted_refresh_token")
    return (
        EventResponse.model_validate(data),
        google_calendar_id,
        calendar_time_zone,
        encrypted_refresh_token,
    )


async def upsert_single_google_event(
    connection: AsyncConnection,
    calendar_connection_id: UUID,
    event: GoogleCalendarEvent,
) -> EventResponse:
    values = _event_row_values(calendar_connection_id, event)
    row = (
        await connection.execute(
            _event_upsert_statement(values).returning(*Event.__table__.c)
        )
    ).mappings().one()
    return EventResponse.model_validate(dict(row))


async def soft_delete_single_event(
    connection: AsyncConnection, *, calendar_connection_id: UUID, google_event_id: str
) -> None:
    await connection.execute(
        update(Event)
        .where(
            Event.calendar_connection_id == calendar_connection_id,
            Event.google_event_id == google_event_id,
            Event.deleted_at.is_(None),
        )
        .values(deleted_at=func.now())
    )
