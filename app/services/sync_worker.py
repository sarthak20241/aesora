import asyncio
import logging
import os
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from uuid import UUID

import psycopg
from fastapi import HTTPException
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from sqlalchemy.orm import InstrumentedAttribute

from app.db import create_database_engine, database_connection, psycopg_conninfo
from app.models import AccountDiscoveryJob, CalendarSyncJob
from app.repositories.calendar_connections import upsert_calendar_connections
from app.repositories.events import apply_google_events_sync
from app.repositories.sync_jobs import (
    ACCOUNT_DISCOVERY_CHANNEL,
    CALENDAR_SYNC_CHANNEL,
    SyncJobModel,
    claim_next_job,
    complete_job,
    compute_retry_delay,
    ensure_initial_calendar_sync_jobs,
    fail_job,
    get_next_wakeup_seconds,
)
from app.services.events_crud import recover_incomplete_outbound_operations
from app.services.google_calendar import GoogleCalendarError, list_owned_calendars_for_user
from app.services.google_events import prepare_calendar_events_sync
from app.services.google_watch import ensure_watch_channels

logger = logging.getLogger(__name__)

DISCOVERY_RECONCILE_INTERVAL = timedelta(hours=6)
CALENDAR_RECONCILE_INTERVAL = timedelta(minutes=15)


class _StaleClaimError(Exception):
    pass


def _classify_job_error(exc: Exception) -> tuple[str, bool]:
    if isinstance(exc, HTTPException):
        return str(exc.detail), exc.status_code == 400
    if isinstance(exc, GoogleCalendarError):
        return exc.detail, exc.status_code in (401, 403)
    return f"Unexpected sync error: {type(exc).__name__}", False


async def _run_one_job(
    engine: AsyncEngine,
    *,
    job_name: str,
    model: SyncJobModel,
    target_column: InstrumentedAttribute[UUID],
    reconcile_interval: timedelta,
    lease_seconds: int,
    work: Callable[[UUID], Awaitable[Callable[[AsyncConnection], Awaitable[None]]]],
) -> bool:
    async with database_connection(commit=True, engine=engine) as connection:
        claim = await claim_next_job(
            connection, model, target_column, lease_seconds=lease_seconds
        )
    if claim is None:
        return False

    started_at = time.monotonic()
    try:
        apply_fn = await work(claim.target_id)
        next_reconcile_at = datetime.now(timezone.utc) + reconcile_interval
        async with database_connection(commit=True, engine=engine) as connection:
            if not await complete_job(
                connection, model, claim, next_reconcile_at=next_reconcile_at
            ):
                raise _StaleClaimError
            await apply_fn(connection)
    except _StaleClaimError:
        logger.warning(
            "Discarded stale %s claim job_id=%s target_id=%s",
            job_name,
            claim.job_id,
            claim.target_id,
        )
        return True
    except Exception as exc:
        detail, pause = _classify_job_error(exc)
        now = datetime.now(timezone.utc)
        retry_at = None if pause else now + compute_retry_delay(claim.attempt_count)
        async with database_connection(commit=True, engine=engine) as connection:
            await fail_job(
                connection,
                model,
                claim,
                error_detail=detail,
                retry_at=retry_at,
                pause=pause,
                now=now,
            )
        logger.warning(
            "Failed %s job_id=%s target_id=%s attempt=%s paused=%s error=%s",
            job_name,
            claim.job_id,
            claim.target_id,
            claim.attempt_count + 1,
            pause,
            detail,
        )
        return True

    latency_ms = round((time.monotonic() - started_at) * 1000)
    logger.info(
        "Completed %s job_id=%s target_id=%s latency_ms=%s",
        job_name,
        claim.job_id,
        claim.target_id,
        latency_ms,
    )
    return True


async def process_one_discovery_job(
    engine: AsyncEngine, *, lease_seconds: int = 60
) -> bool:
    async def work(user_id: UUID) -> Callable[[AsyncConnection], Awaitable[None]]:
        _, calendars = await list_owned_calendars_for_user(user_id=user_id, engine=engine)

        async def apply(connection: AsyncConnection) -> None:
            connection_ids = await upsert_calendar_connections(connection, user_id, calendars)
            await ensure_initial_calendar_sync_jobs(connection, connection_ids)

        return apply

    return await _run_one_job(
        engine,
        job_name="account_discovery",
        model=AccountDiscoveryJob,
        target_column=AccountDiscoveryJob.user_id,
        reconcile_interval=DISCOVERY_RECONCILE_INTERVAL,
        lease_seconds=lease_seconds,
        work=work,
    )


async def process_one_calendar_sync_job(
    engine: AsyncEngine, *, lease_seconds: int = 60
) -> bool:
    interval = timedelta(seconds=int(os.getenv(
        "CALENDAR_RECONCILE_SECONDS", str(int(CALENDAR_RECONCILE_INTERVAL.total_seconds()))
    )))
    if interval <= timedelta(0):
        raise ValueError("CALENDAR_RECONCILE_SECONDS must be positive")

    async def work(calendar_connection_id: UUID) -> Callable[[AsyncConnection], Awaitable[None]]:
        connection_id, _, events, next_sync_token, full_sync = (
            await prepare_calendar_events_sync(calendar_connection_id, engine=engine)
        )

        async def apply(connection: AsyncConnection) -> None:
            await apply_google_events_sync(
                connection,
                calendar_connection_id=connection_id,
                events=events,
                next_sync_token=next_sync_token,
                full_sync=full_sync,
            )

        return apply

    return await _run_one_job(
        engine,
        job_name="calendar_sync",
        model=CalendarSyncJob,
        target_column=CalendarSyncJob.calendar_connection_id,
        reconcile_interval=interval,
        lease_seconds=lease_seconds,
        work=work,
    )


async def drain_due_jobs(
    engine: AsyncEngine, *, lease_seconds: int = 60, stop_event: asyncio.Event | None = None
) -> int:
    await recover_incomplete_outbound_operations(engine=engine)
    processed = 0
    while stop_event is None or not stop_event.is_set():
        did_work = await process_one_discovery_job(engine, lease_seconds=lease_seconds)
        if not did_work:
            did_work = await process_one_calendar_sync_job(engine, lease_seconds=lease_seconds)
        if not did_work:
            return processed
        processed += 1
    return processed


async def _wait_for_wakeup(
    listen_conn: psycopg.AsyncConnection,
    wait_seconds: float,
    stop_event: asyncio.Event,
) -> None:
    async def wait_notify() -> None:
        async for _ in listen_conn.notifies(timeout=wait_seconds, stop_after=1):
            return

    notify_task = asyncio.create_task(wait_notify())
    stop_task = asyncio.create_task(stop_event.wait())
    done, pending = await asyncio.wait(
        {notify_task, stop_task},
        return_when=asyncio.FIRST_COMPLETED,
    )
    for task in pending:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    for task in done:
        task.result()


async def run_worker(
    stop_event: asyncio.Event | None = None,
    *,
    max_wait_seconds: float = 30.0,
    lease_seconds: int = 60,
) -> None:
    shutdown = stop_event or asyncio.Event()
    engine = create_database_engine()
    conninfo = psycopg_conninfo()

    try:
        while not shutdown.is_set():
            try:
                async with await psycopg.AsyncConnection.connect(
                    conninfo, autocommit=True
                ) as listen_conn:
                    await listen_conn.execute(f"LISTEN {ACCOUNT_DISCOVERY_CHANNEL}")
                    await listen_conn.execute(f"LISTEN {CALENDAR_SYNC_CHANNEL}")
                    logger.info("Sync worker listening on PostgreSQL channels")

                    while not shutdown.is_set():
                        await drain_due_jobs(engine, lease_seconds=lease_seconds, stop_event=shutdown)
                        if shutdown.is_set():
                            break
                        await ensure_watch_channels(engine=engine)
                        async with database_connection(engine=engine) as connection:
                            wait_seconds = await get_next_wakeup_seconds(
                                connection, max_wait_seconds=max_wait_seconds
                            )
                        await _wait_for_wakeup(listen_conn, wait_seconds, shutdown)
            except (psycopg.OperationalError, OperationalError):
                if shutdown.is_set():
                    break
                logger.warning("Worker lost PostgreSQL connection; reconnecting in 2s")
                try:
                    await asyncio.wait_for(shutdown.wait(), timeout=2.0)
                except TimeoutError:
                    pass
    finally:
        await engine.dispose()
