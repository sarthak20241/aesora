from datetime import date, datetime
from uuid import UUID

from pydantic import BaseModel, Field


class GoogleEventDateTime(BaseModel):
    date_time: datetime | None = Field(default=None, alias="dateTime")
    date_only: date | None = Field(default=None, alias="date")
    time_zone: str | None = Field(default=None, alias="timeZone")


class GoogleCalendarEvent(BaseModel):
    id: str
    etag: str | None = None
    status: str | None = None
    summary: str | None = None
    description: str | None = None
    location: str | None = None
    start: GoogleEventDateTime | None = None
    end: GoogleEventDateTime | None = None
    recurrence: list[str] | None = None

    @property
    def is_cancelled(self) -> bool:
        return self.status == "cancelled"


class GoogleEventsListPage(BaseModel):
    items: list[GoogleCalendarEvent] = Field(default_factory=list)
    next_page_token: str | None = Field(default=None, alias="nextPageToken")
    next_sync_token: str | None = Field(default=None, alias="nextSyncToken")


class CalendarEventSyncResult(BaseModel):
    calendar_connection_id: UUID
    google_calendar_id: str
    full_sync: bool
    upserted_count: int
    deleted_count: int
    sync_token_updated: bool
