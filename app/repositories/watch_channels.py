from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import and_, delete, exists, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from app.models import CalendarConnection, CalendarSyncJob, User, WatchChannel


async def get_connections_needing_watch(
    connection: AsyncConnection,
    *,
    renew_before: timedelta = timedelta(hours=24),
    now: datetime | None = None,
) -> list[tuple[UUID, str, str]]:
    current_time = now or datetime.now(timezone.utc)
    renew_cutoff = current_time + renew_before
    pending_cutoff = current_time - timedelta(minutes=5)

    has_valid_watch = exists(
        select(WatchChannel.id).where(
            WatchChannel.calendar_connection_id == CalendarConnection.id,
            or_(
                and_(WatchChannel.status == "active", WatchChannel.expires_at > renew_cutoff),
                and_(WatchChannel.status == "pending", WatchChannel.created_at > pending_cutoff),
            ),
        )
    )
    has_paused_job = exists(
        select(CalendarSyncJob.id).where(
            CalendarSyncJob.calendar_connection_id == CalendarConnection.id,
            CalendarSyncJob.paused_at.is_not(None),
        )
    )
    statement = (
        select(
            CalendarConnection.id,
            CalendarConnection.google_calendar_id,
            User.google_refresh_token_encrypted,
        )
        .join(User, CalendarConnection.user_id == User.id)
        .where(
            User.google_refresh_token_encrypted.is_not(None),
            ~has_valid_watch,
            ~has_paused_job,
        )
    )
    rows = (await connection.execute(statement)).all()
    return [(r[0], r[1], r[2]) for r in rows]


async def create_pending_watch_channel(
    connection: AsyncConnection,
    *,
    calendar_connection_id: UUID,
    channel_id: str,
    verification_token: str,
    now: datetime | None = None,
) -> None:
    current_time = now or datetime.now(timezone.utc)
    await connection.execute(
        insert(WatchChannel).values(
            calendar_connection_id=calendar_connection_id,
            channel_id=channel_id,
            verification_token=verification_token,
            status="pending",
            created_at=current_time,
        )
    )


async def activate_watch_channel(
    connection: AsyncConnection,
    *,
    calendar_connection_id: UUID,
    channel_id: str,
    resource_id: str,
    expires_at: datetime | None,
) -> list[tuple[str, str]]:
    old_channels = (
        await connection.execute(
            update(WatchChannel)
            .where(
                WatchChannel.calendar_connection_id == calendar_connection_id,
                WatchChannel.channel_id != channel_id,
                WatchChannel.status.in_(("active", "pending")),
            )
            .values(status="stopped")
            .returning(WatchChannel.channel_id, WatchChannel.resource_id)
        )
    ).all()

    await connection.execute(
        update(WatchChannel)
        .where(WatchChannel.channel_id == channel_id)
        .values(
            status="active",
            resource_id=resource_id,
            expires_at=expires_at,
        )
    )
    return [(cid, rid) for cid, rid in old_channels if rid is not None]


async def delete_pending_watch_channel(connection: AsyncConnection, channel_id: str) -> None:
    await connection.execute(
        delete(WatchChannel).where(
            WatchChannel.channel_id == channel_id, WatchChannel.status == "pending"
        )
    )


async def get_watch_channel_by_id(
    connection: AsyncConnection, channel_id: str
) -> tuple[UUID, str, str | None, str, datetime | None] | None:
    row = (
        await connection.execute(
            select(
                WatchChannel.calendar_connection_id,
                WatchChannel.verification_token,
                WatchChannel.resource_id,
                WatchChannel.status,
                WatchChannel.expires_at,
            ).where(WatchChannel.channel_id == channel_id)
        )
    ).one_or_none()
    if row is None:
        return None
    return row[0], row[1], row[2], row[3], row[4]
