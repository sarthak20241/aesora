from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from app.models import CalendarConnection, User
from app.schemas.google_calendar import GoogleOwnedCalendar


async def get_user_refresh_token(
    connection: AsyncConnection,
    *,
    user_id: UUID | None = None,
    email: str | None = None,
) -> tuple[UUID, str | None] | None:
    statement = select(User.id, User.google_refresh_token_encrypted)
    if user_id is not None:
        statement = statement.where(User.id == user_id)
    elif email is not None:
        statement = statement.where(User.email == email)
    else:
        statement = statement.limit(2)

    rows = (await connection.execute(statement)).all()
    if not rows:
        return None
    if user_id is None and email is None and len(rows) > 1:
        raise ValueError("Multiple users exist; specify user_id or email")
    resolved_user_id, encrypted_refresh_token = rows[0]
    return resolved_user_id, encrypted_refresh_token


async def upsert_calendar_connections(
    connection: AsyncConnection,
    user_id: UUID,
    calendars: list[GoogleOwnedCalendar],
) -> list[UUID]:
    if not calendars:
        return []

    rows = [
        {
            "google_calendar_id": calendar.id,
            "user_id": user_id,
            "title": calendar.display_name,
            "time_zone": calendar.time_zone,
            "is_primary": calendar.primary,
        }
        for calendar in calendars
    ]
    statement = insert(CalendarConnection).values(rows)
    upsert = statement.on_conflict_do_update(
        index_elements=[CalendarConnection.google_calendar_id],
        set_={
            "user_id": statement.excluded.user_id,
            "title": statement.excluded.title,
            "time_zone": statement.excluded.time_zone,
            "is_primary": statement.excluded.is_primary,
        },
    ).returning(CalendarConnection.id)
    return list((await connection.execute(upsert)).scalars().all())
