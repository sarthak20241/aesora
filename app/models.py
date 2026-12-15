from datetime import date, datetime
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    email: Mapped[str] = mapped_column(String, unique=True)
    display_name: Mapped[str] = mapped_column(String)


class CalendarConnection(Base):
    __tablename__ = "calendar_connections"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    google_calendar_id: Mapped[str] = mapped_column(String, unique=True)
    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", name="fk_calendar_connections_user_id"), index=True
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
