from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from app.models import CalendarConnection, OutboundOperation, User


@dataclass(frozen=True, slots=True)
class OutboundOperationRecord:
    id: UUID
    user_id: UUID
    calendar_connection_id: UUID
    operation_type: str
    idempotency_key: str | None
    request_hash: str
    target_event_id: UUID | None
    google_event_id: str
    expected_etag: str | None
    payload: dict[str, Any] | None
    status: str
    response_status: int | None
    response_body: dict[str, Any] | None


def _to_record(row: dict[str, Any]) -> OutboundOperationRecord:
    return OutboundOperationRecord(
        id=row["id"],
        user_id=row["user_id"],
        calendar_connection_id=row["calendar_connection_id"],
        operation_type=row["operation_type"],
        idempotency_key=row["idempotency_key"],
        request_hash=row["request_hash"],
        target_event_id=row["target_event_id"],
        google_event_id=row["google_event_id"],
        expected_etag=row["expected_etag"],
        payload=row["payload"],
        status=row["status"],
        response_status=row["response_status"],
        response_body=row["response_body"],
    )


async def lock_outbound_operation_by_key(
    connection: AsyncConnection,
    *,
    user_id: UUID,
    idempotency_key: str,
) -> OutboundOperationRecord | None:
    key = f"aesora:outbound:{user_id}:{idempotency_key}"
    await connection.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(key, 0))))
    row = (
        await connection.execute(
            select(*OutboundOperation.__table__.c).where(
                OutboundOperation.user_id == user_id,
                OutboundOperation.idempotency_key == idempotency_key,
            )
        )
    ).mappings().one_or_none()
    return None if row is None else _to_record(dict(row))


async def create_outbound_operation(
    connection: AsyncConnection,
    *,
    user_id: UUID,
    calendar_connection_id: UUID,
    operation_type: str,
    idempotency_key: str | None,
    request_hash: str,
    target_event_id: UUID | None,
    google_event_id: str,
    expected_etag: str | None,
    payload: dict[str, Any] | None,
) -> UUID:
    now = datetime.now(timezone.utc)
    result = await connection.execute(
        insert(OutboundOperation)
        .values(
            user_id=user_id,
            calendar_connection_id=calendar_connection_id,
            operation_type=operation_type,
            idempotency_key=idempotency_key,
            request_hash=request_hash,
            target_event_id=target_event_id,
            google_event_id=google_event_id,
            expected_etag=expected_etag,
            payload=payload,
            status="pending",
            created_at=now,
            updated_at=now,
        )
        .returning(OutboundOperation.id)
    )
    return result.scalar_one()


async def mark_outbound_operation_google_confirmed(
    connection: AsyncConnection, operation_id: UUID
) -> None:
    await connection.execute(
        update(OutboundOperation)
        .where(OutboundOperation.id == operation_id)
        .values(status="google_confirmed", updated_at=datetime.now(timezone.utc))
    )


async def complete_outbound_operation(
    connection: AsyncConnection,
    operation_id: UUID,
    *,
    target_event_id: UUID | None,
    response_status: int,
    response_body: dict[str, Any] | None,
) -> None:
    await connection.execute(
        update(OutboundOperation)
        .where(OutboundOperation.id == operation_id)
        .values(
            status="completed",
            target_event_id=target_event_id,
            response_status=response_status,
            response_body=response_body,
            last_error=None,
            updated_at=datetime.now(timezone.utc),
        )
    )


async def fail_outbound_operation(
    connection: AsyncConnection,
    operation_id: UUID,
    *,
    error_detail: str,
    response_status: int | None = None,
) -> None:
    await connection.execute(
        update(OutboundOperation)
        .where(OutboundOperation.id == operation_id)
        .values(
            status="failed",
            response_status=response_status,
            last_error=error_detail[:500],
            updated_at=datetime.now(timezone.utc),
        )
    )


async def list_incomplete_outbound_operations(
    connection: AsyncConnection, *, older_than_seconds: int = 15
) -> list[tuple[OutboundOperationRecord, str, str | None]]:
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=older_than_seconds)
    statement = (
        select(
            *OutboundOperation.__table__.c,
            CalendarConnection.google_calendar_id.label("_google_calendar_id"),
            User.google_refresh_token_encrypted.label("_encrypted_refresh_token"),
        )
        .join(
            CalendarConnection,
            OutboundOperation.calendar_connection_id == CalendarConnection.id,
        )
        .join(User, OutboundOperation.user_id == User.id)
        .where(
            OutboundOperation.status.in_(("pending", "google_confirmed")),
            OutboundOperation.updated_at <= cutoff,
        )
        .order_by(OutboundOperation.created_at.asc())
        .limit(20)
    )
    rows = (await connection.execute(statement)).mappings().all()
    results = []
    for row in rows:
        data = dict(row)
        google_calendar_id = data.pop("_google_calendar_id")
        encrypted_refresh_token = data.pop("_encrypted_refresh_token")
        results.append((_to_record(data), google_calendar_id, encrypted_refresh_token))
    return results
