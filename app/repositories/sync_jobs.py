from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from sqlalchemy import and_, case, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.orm import InstrumentedAttribute

from app.models import AccountDiscoveryJob, CalendarSyncJob

ACCOUNT_DISCOVERY_CHANNEL = "account_discovery_due"
CALENDAR_SYNC_CHANNEL = "calendar_sync_due"

type SyncJobModel = type[AccountDiscoveryJob] | type[CalendarSyncJob]


@dataclass(frozen=True, slots=True)
class ClaimedSyncJob:
    job_id: UUID
    target_id: UUID
    claim_id: UUID
    claimed_version: int
    attempt_count: int


def compute_retry_delay(attempt_count: int) -> timedelta:
    seconds = min(5 * (2**attempt_count), 300)
    return timedelta(seconds=seconds)


async def enqueue_account_discovery(connection: AsyncConnection, user_id: UUID) -> None:
    now = datetime.now(timezone.utc)
    statement = insert(AccountDiscoveryJob).values(
        user_id=user_id,
        requested_version=1,
        completed_version=0,
        pending_since=now,
        attempt_count=0,
    )
    upsert = statement.on_conflict_do_update(
        index_elements=[AccountDiscoveryJob.user_id],
        set_={
            "requested_version": AccountDiscoveryJob.requested_version + 1,
            "pending_since": func.coalesce(AccountDiscoveryJob.pending_since, now),
            "retry_at": None,
            "attempt_count": 0,
            "paused_at": None,
            "last_error": None,
        },
    )
    await connection.execute(upsert)
    await connection.execute(text(f"NOTIFY {ACCOUNT_DISCOVERY_CHANNEL}"))


async def ensure_initial_calendar_sync_jobs(
    connection: AsyncConnection,
    calendar_connection_ids: list[UUID],
) -> list[UUID]:
    if not calendar_connection_ids:
        return []

    now = datetime.now(timezone.utc)
    rows = [
        {
            "calendar_connection_id": connection_id,
            "requested_version": 1,
            "completed_version": 0,
            "pending_since": now,
            "attempt_count": 0,
        }
        for connection_id in calendar_connection_ids
    ]
    statement = (
        insert(CalendarSyncJob)
        .values(rows)
        .on_conflict_do_nothing(index_elements=[CalendarSyncJob.calendar_connection_id])
        .returning(CalendarSyncJob.calendar_connection_id)
    )
    scheduled_ids = list((await connection.execute(statement)).scalars().all())
    unpaused = await connection.execute(
        update(CalendarSyncJob)
        .where(
            CalendarSyncJob.calendar_connection_id.in_(calendar_connection_ids),
            CalendarSyncJob.paused_at.is_not(None),
        )
        .values(
            requested_version=CalendarSyncJob.requested_version + 1,
            pending_since=func.coalesce(CalendarSyncJob.pending_since, now),
            retry_at=None,
            attempt_count=0,
            paused_at=None,
            last_error=None,
        )
    )
    if scheduled_ids or (unpaused.rowcount or 0) > 0:
        await connection.execute(text(f"NOTIFY {CALENDAR_SYNC_CHANNEL}"))
    return scheduled_ids


async def mark_calendar_sync_due(
    connection: AsyncConnection, calendar_connection_id: UUID
) -> None:
    now = datetime.now(timezone.utc)
    statement = insert(CalendarSyncJob).values(
        calendar_connection_id=calendar_connection_id,
        requested_version=1,
        completed_version=0,
        pending_since=now,
        attempt_count=0,
    )
    upsert = statement.on_conflict_do_update(
        index_elements=[CalendarSyncJob.calendar_connection_id],
        set_={
            "requested_version": CalendarSyncJob.requested_version + 1,
            "pending_since": func.coalesce(CalendarSyncJob.pending_since, now),
            "retry_at": None,
        },
    )
    await connection.execute(upsert)
    await connection.execute(text(f"NOTIFY {CALENDAR_SYNC_CHANNEL}"))


async def claim_next_job(
    connection: AsyncConnection,
    model: SyncJobModel,
    target_column: InstrumentedAttribute[UUID],
    *,
    lease_seconds: int = 60,
    now: datetime | None = None,
) -> ClaimedSyncJob | None:
    current_time = now or datetime.now(timezone.utc)
    eligible = and_(
        model.paused_at.is_(None),
        or_(
            model.requested_version > model.completed_version,
            and_(model.next_reconcile_at.is_not(None), model.next_reconcile_at <= current_time),
        ),
        or_(model.retry_at.is_(None), model.retry_at <= current_time),
        or_(model.leased_until.is_(None), model.leased_until <= current_time),
    )
    pick_stmt = (
        select(model.id, target_column, model.requested_version, model.attempt_count)
        .where(eligible)
        .order_by(
            model.pending_since.asc().nulls_last(),
            model.next_reconcile_at.asc().nulls_last(),
            model.id.asc(),
        )
        .with_for_update(skip_locked=True)
        .limit(1)
    )
    row = (await connection.execute(pick_stmt)).one_or_none()
    if row is None:
        return None

    job_id, target_id, requested_version, attempt_count = row
    claim_id = uuid4()
    await connection.execute(
        update(model)
        .where(model.id == job_id)
        .values(
            claim_id=claim_id,
            leased_until=current_time + timedelta(seconds=lease_seconds),
        )
    )
    return ClaimedSyncJob(
        job_id=job_id,
        target_id=target_id,
        claim_id=claim_id,
        claimed_version=requested_version,
        attempt_count=attempt_count,
    )


async def complete_job(
    connection: AsyncConnection,
    model: SyncJobModel,
    claim: ClaimedSyncJob,
    *,
    next_reconcile_at: datetime,
) -> bool:
    result = await connection.execute(
        update(model)
        .where(model.id == claim.job_id, model.claim_id == claim.claim_id)
        .values(
            completed_version=func.greatest(model.completed_version, claim.claimed_version),
            pending_since=case(
                (model.requested_version <= claim.claimed_version, None),
                else_=model.pending_since,
            ),
            next_reconcile_at=next_reconcile_at,
            retry_at=None,
            attempt_count=0,
            claim_id=None,
            leased_until=None,
            paused_at=None,
            last_error=None,
        )
    )
    return (result.rowcount or 0) == 1


async def fail_job(
    connection: AsyncConnection,
    model: SyncJobModel,
    claim: ClaimedSyncJob,
    *,
    error_detail: str,
    retry_at: datetime | None,
    pause: bool,
    now: datetime | None = None,
) -> bool:
    current_time = now or datetime.now(timezone.utc)
    result = await connection.execute(
        update(model)
        .where(model.id == claim.job_id, model.claim_id == claim.claim_id)
        .values(
            attempt_count=model.attempt_count + 1,
            retry_at=None if pause else retry_at,
            paused_at=current_time if pause else None,
            last_error=error_detail[:500],
            claim_id=None,
            leased_until=None,
        )
    )
    return (result.rowcount or 0) == 1


async def get_next_wakeup_seconds(
    connection: AsyncConnection, *, max_wait_seconds: float = 30.0, now: datetime | None = None
) -> float:
    current_time = now or datetime.now(timezone.utc)
    earliest: datetime | None = None

    for model in (AccountDiscoveryJob, CalendarSyncJob):
        row = (
            await connection.execute(
                select(
                    func.min(model.next_reconcile_at),
                    func.min(model.retry_at),
                    func.min(model.leased_until),
                ).where(model.paused_at.is_(None))
            )
        ).one()
        for candidate in row:
            if candidate is not None and (earliest is None or candidate < earliest):
                earliest = candidate

    if earliest is None:
        return max_wait_seconds
    delta = (earliest - current_time).total_seconds()
    return max(0.5, min(delta, max_wait_seconds))


async def acquire_calendar_lease(
    connection: AsyncConnection,
    calendar_connection_id: UUID,
    *,
    lease_seconds: int = 30,
    now: datetime | None = None,
) -> UUID | None:
    current_time = now or datetime.now(timezone.utc)
    await connection.execute(
        insert(CalendarSyncJob)
        .values(
            calendar_connection_id=calendar_connection_id,
            requested_version=0,
            completed_version=0,
            attempt_count=0,
        )
        .on_conflict_do_nothing(index_elements=[CalendarSyncJob.calendar_connection_id])
    )
    row = (
        await connection.execute(
            select(CalendarSyncJob.id, CalendarSyncJob.leased_until)
            .where(CalendarSyncJob.calendar_connection_id == calendar_connection_id)
            .with_for_update()
        )
    ).one()
    job_id, leased_until = row
    if leased_until is not None and leased_until > current_time:
        return None

    claim_id = uuid4()
    await connection.execute(
        update(CalendarSyncJob)
        .where(CalendarSyncJob.id == job_id)
        .values(
            claim_id=claim_id,
            leased_until=current_time + timedelta(seconds=lease_seconds),
        )
    )
    return claim_id


async def release_calendar_lease(
    connection: AsyncConnection,
    calendar_connection_id: UUID,
    claim_id: UUID,
) -> None:
    await connection.execute(
        update(CalendarSyncJob)
        .where(
            CalendarSyncJob.calendar_connection_id == calendar_connection_id,
            CalendarSyncJob.claim_id == claim_id,
        )
        .values(claim_id=None, leased_until=None)
    )
