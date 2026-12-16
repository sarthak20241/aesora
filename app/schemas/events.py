from datetime import date, datetime, timezone
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class CalendarConnectionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    google_calendar_id: str
    title: str
    time_zone: str | None
    is_primary: bool
    synced: bool


class RecurrenceInput(BaseModel):
    frequency: Literal["DAILY", "WEEKLY", "MONTHLY"]
    interval: int = Field(default=1, ge=1)
    count: int | None = Field(default=None, ge=1)
    until: date | datetime | None = None

    @model_validator(mode="after")
    def validate_end_condition(self) -> "RecurrenceInput":
        if self.count is not None and self.until is not None:
            raise ValueError("Provide either count or until, not both")
        return self

    def to_rrule(self, *, all_day: bool) -> str:
        parts = [f"FREQ={self.frequency}", f"INTERVAL={self.interval}"]
        if self.count is not None:
            parts.append(f"COUNT={self.count}")
        elif self.until is not None:
            if all_day:
                until_date = (
                    self.until.date() if isinstance(self.until, datetime) else self.until
                )
                parts.append(f"UNTIL={until_date:%Y%m%d}")
            elif isinstance(self.until, datetime):
                until_utc = (
                    self.until.replace(tzinfo=timezone.utc)
                    if self.until.tzinfo is None
                    else self.until.astimezone(timezone.utc)
                )
                parts.append(f"UNTIL={until_utc:%Y%m%dT%H%M%SZ}")
            else:
                parts.append(f"UNTIL={self.until:%Y%m%d}T235959Z")
        return "RRULE:" + ";".join(parts)


class EventCreateRequest(BaseModel):
    calendar_connection_id: UUID
    title: str = Field(min_length=1)
    description: str | None = None
    location: str | None = None
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    starts_on: date | None = None
    ends_on: date | None = None
    time_zone: str | None = None
    recurrence: RecurrenceInput | None = None

    @model_validator(mode="after")
    def validate_time_range(self) -> "EventCreateRequest":
        timed = self.starts_at is not None or self.ends_at is not None
        all_day = self.starts_on is not None or self.ends_on is not None
        if timed and all_day:
            raise ValueError("Provide either timed bounds or all-day bounds, not both")
        if timed:
            if self.starts_at is None or self.ends_at is None:
                raise ValueError("Both starts_at and ends_at are required")
            if self.starts_at.tzinfo is None or self.ends_at.tzinfo is None:
                raise ValueError("starts_at and ends_at must include a timezone offset")
            if self.ends_at <= self.starts_at:
                raise ValueError("ends_at must be after starts_at")
            return self
        if all_day:
            if self.starts_on is None or self.ends_on is None:
                raise ValueError("Both starts_on and ends_on are required")
            if self.ends_on <= self.starts_on:
                raise ValueError("ends_on must be after starts_on")
            return self
        raise ValueError("Provide either starts_at/ends_at or starts_on/ends_on")


class EventUpdateRequest(BaseModel):
    title: str | None = Field(default=None, min_length=1)
    description: str | None = None
    location: str | None = None
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    starts_on: date | None = None
    ends_on: date | None = None
    time_zone: str | None = None
    recurrence: RecurrenceInput | None = None

    @model_validator(mode="after")
    def validate_time_range(self) -> "EventUpdateRequest":
        timed = self.starts_at is not None or self.ends_at is not None
        all_day = self.starts_on is not None or self.ends_on is not None
        if timed and all_day:
            raise ValueError("Provide either timed bounds or all-day bounds, not both")
        if timed:
            if self.starts_at is None or self.ends_at is None:
                raise ValueError("Both starts_at and ends_at are required when updating times")
            if self.starts_at.tzinfo is None or self.ends_at.tzinfo is None:
                raise ValueError("starts_at and ends_at must include a timezone offset")
            if self.ends_at <= self.starts_at:
                raise ValueError("ends_at must be after starts_at")
        if all_day:
            if self.starts_on is None or self.ends_on is None:
                raise ValueError("Both starts_on and ends_on are required when updating dates")
            if self.ends_on <= self.starts_on:
                raise ValueError("ends_on must be after starts_on")
        return self


class EventResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    calendar_connection_id: UUID
    google_event_id: str
    etag: str | None
    title: str | None
    description: str | None
    location: str | None
    starts_at: datetime | None
    ends_at: datetime | None
    starts_on: date | None
    ends_on: date | None
    time_zone: str | None
    recurrence: list[str] | None
