from uuid import UUID

from pydantic import BaseModel, Field


class GoogleOwnedCalendar(BaseModel):
    id: str
    summary: str | None = None
    summary_override: str | None = Field(default=None, alias="summaryOverride")
    primary: bool = False
    access_role: str = Field(alias="accessRole")
    time_zone: str | None = Field(default=None, alias="timeZone")

    @property
    def display_name(self) -> str:
        return self.summary_override or self.summary or self.id


class GoogleCalendarListPage(BaseModel):
    items: list[GoogleOwnedCalendar] = Field(default_factory=list)
    next_page_token: str | None = Field(default=None, alias="nextPageToken")


class CalendarDiscoveryResult(BaseModel):
    user_id: UUID
    connection_ids: list[UUID]
    newly_scheduled_connection_ids: list[UUID]
