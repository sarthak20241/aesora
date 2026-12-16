from datetime import date, datetime, timezone
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class SyncJobMixin:
    requested_version: Mapped[int] = mapped_column(BigInteger, default=1)
    completed_version: Mapped[int] = mapped_column(BigInteger, default=0)
    pending_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_reconcile_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    claim_id: Mapped[UUID | None]
    leased_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    paused_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)


class User(Base):
    __tablename__ = "users"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    email: Mapped[str] = mapped_column(String, unique=True)
    display_name: Mapped[str] = mapped_column(String)
    google_subject: Mapped[str | None] = mapped_column(String, unique=True)
    google_refresh_token_encrypted: Mapped[str | None] = mapped_column(Text)


class CalendarConnection(Base):
    __tablename__ = "calendar_connections"
    __table_args__ = (
        UniqueConstraint("user_id", "google_calendar_id", name="uq_calendar_connections_user_google_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    google_calendar_id: Mapped[str] = mapped_column(String)
    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", name="fk_calendar_connections_user_id"), index=True
    )
    title: Mapped[str] = mapped_column(String)
    time_zone: Mapped[str | None] = mapped_column(String)
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False)
    sync_token: Mapped[str | None] = mapped_column(String)


class AccountDiscoveryJob(SyncJobMixin, Base):
    __tablename__ = "account_discovery_jobs"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        ForeignKey(
            "users.id",
            name="fk_account_discovery_jobs_user_id",
            ondelete="CASCADE",
        ),
        unique=True,
    )


class CalendarSyncJob(SyncJobMixin, Base):
    __tablename__ = "calendar_sync_jobs"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    calendar_connection_id: Mapped[UUID] = mapped_column(
        ForeignKey(
            "calendar_connections.id",
            name="fk_calendar_sync_jobs_calendar_connection_id",
            ondelete="CASCADE",
        ),
        unique=True,
    )


class WatchChannel(Base):
    __tablename__ = "watch_channels"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    calendar_connection_id: Mapped[UUID] = mapped_column(
        ForeignKey(
            "calendar_connections.id",
            name="fk_watch_channels_calendar_connection_id",
            ondelete="CASCADE",
        ),
        index=True,
    )
    channel_id: Mapped[str] = mapped_column(String, unique=True)
    verification_token: Mapped[str] = mapped_column(String)
    resource_id: Mapped[str | None] = mapped_column(String)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String, default="pending")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )


class Event(Base):
    __tablename__ = "events"
    __table_args__ = (
        UniqueConstraint(
            "calendar_connection_id", "google_event_id", name="uq_events_calendar_google_id"
        ),
        CheckConstraint(
            """
            (starts_at IS NOT NULL AND ends_at IS NOT NULL AND ends_at > starts_at
                AND starts_on IS NULL AND ends_on IS NULL)
            OR
            (starts_on IS NOT NULL AND ends_on IS NOT NULL AND ends_on > starts_on
                AND starts_at IS NULL AND ends_at IS NULL)
            """,
            name="ck_events_time_range",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    calendar_connection_id: Mapped[UUID] = mapped_column(
        ForeignKey("calendar_connections.id", name="fk_events_calendar_connection_id")
    )
    google_event_id: Mapped[str] = mapped_column(String)
    etag: Mapped[str | None] = mapped_column(String)
    title: Mapped[str | None] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text)
    location: Mapped[str | None] = mapped_column(Text)
    starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    starts_on: Mapped[date | None]
    ends_on: Mapped[date | None]
    time_zone: Mapped[str | None] = mapped_column(String)
    recurrence: Mapped[list[str] | None] = mapped_column(ARRAY(Text))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class OutboundOperation(Base):
    __tablename__ = "outbound_operations"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "idempotency_key", name="uq_outbound_operations_user_idempotency"
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", name="fk_outbound_operations_user_id", ondelete="CASCADE"),
        index=True,
    )
    calendar_connection_id: Mapped[UUID] = mapped_column(
        ForeignKey(
            "calendar_connections.id",
            name="fk_outbound_operations_calendar_connection_id",
            ondelete="CASCADE",
        ),
        index=True,
    )
    operation_type: Mapped[str] = mapped_column(String)
    idempotency_key: Mapped[str | None] = mapped_column(String)
    request_hash: Mapped[str] = mapped_column(String)
    target_event_id: Mapped[UUID | None]
    google_event_id: Mapped[str] = mapped_column(String)
    expected_etag: Mapped[str | None] = mapped_column(String)
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(String, default="pending")
    response_status: Mapped[int | None] = mapped_column(Integer)
    response_body: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )
