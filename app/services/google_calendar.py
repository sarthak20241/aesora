from contextlib import AsyncExitStack
from uuid import UUID

import httpx
from pydantic import SecretStr, ValidationError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.db import database_connection
from app.repositories.calendar_connections import get_user_refresh_token, upsert_calendar_connections
from app.repositories.sync_jobs import ensure_initial_calendar_sync_jobs
from app.schemas.google_calendar import (
    CalendarDiscoveryResult,
    GoogleCalendarListPage,
    GoogleOwnedCalendar,
)
from app.services.google_oauth import refresh_google_access_token

GOOGLE_CALENDAR_LIST_URL = "https://www.googleapis.com/calendar/v3/users/me/calendarList"


class GoogleCalendarError(RuntimeError):
    def __init__(self, detail: str, *, status_code: int | None = None) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code

    @classmethod
    def from_response(cls, response: httpx.Response, detail: str) -> "GoogleCalendarError":
        status = response.status_code
        if status == 403:
            try:
                reasons = {error["reason"] for error in response.json()["error"]["errors"]}
            except (KeyError, TypeError, ValueError):
                reasons = set()
            if reasons & {"rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded"}:
                return cls("Google Calendar rate limit exceeded", status_code=429)
        if status in (401, 403):
            return cls("Google Calendar permission is missing or expired. Reconnect Google Calendar.", status_code=status)
        return cls(detail, status_code=status)


async def _fetch_calendar_list_page(
    client: httpx.AsyncClient,
    access_token: SecretStr,
    page_token: str | None = None,
) -> GoogleCalendarListPage:
    params = {"minAccessRole": "owner", "showHidden": "true"}
    if page_token:
        params["pageToken"] = page_token

    headers = {"Authorization": f"Bearer {access_token.get_secret_value()}"}
    try:
        response = await client.get(GOOGLE_CALENDAR_LIST_URL, params=params, headers=headers)
        response.raise_for_status()
        return GoogleCalendarListPage.model_validate_json(response.content)
    except httpx.HTTPStatusError as exc:
        raise GoogleCalendarError.from_response(exc.response, "Google calendar list request failed") from None
    except (httpx.RequestError, ValidationError):
        raise GoogleCalendarError("Google calendar list request failed") from None


async def list_owned_calendars(
    access_token: SecretStr, *, client: httpx.AsyncClient | None = None
) -> list[GoogleOwnedCalendar]:
    calendars: list[GoogleOwnedCalendar] = []
    seen_page_tokens: set[str] = set()
    page_token: str | None = None

    async with AsyncExitStack() as stack:
        http_client = client or await stack.enter_async_context(httpx.AsyncClient(timeout=10))
        while True:
            page = await _fetch_calendar_list_page(http_client, access_token, page_token)
            calendars.extend(item for item in page.items if item.access_role == "owner")
            if not page.next_page_token:
                return calendars
            if page.next_page_token in seen_page_tokens:
                raise GoogleCalendarError("Google calendar list returned a duplicate page token")
            seen_page_tokens.add(page.next_page_token)
            page_token = page.next_page_token


async def _load_user_refresh_token(
    *,
    user_id: UUID | None = None,
    email: str | None = None,
    engine: AsyncEngine | None = None,
) -> tuple[UUID, str]:
    try:
        async with database_connection(engine=engine) as connection:
            row = await get_user_refresh_token(connection, user_id=user_id, email=email)
    except ValueError as exc:
        raise GoogleCalendarError(str(exc)) from None

    if row is None:
        raise GoogleCalendarError("No matching user found in PostgreSQL")
    resolved_user_id, encrypted_refresh_token = row
    if not encrypted_refresh_token:
        raise GoogleCalendarError("User does not have a saved Google refresh token")
    return resolved_user_id, encrypted_refresh_token


async def list_owned_calendars_for_user(
    *,
    user_id: UUID | None = None,
    email: str | None = None,
    engine: AsyncEngine | None = None,
) -> tuple[UUID, list[GoogleOwnedCalendar]]:
    resolved_user_id, encrypted_refresh_token = await _load_user_refresh_token(
        user_id=user_id, email=email, engine=engine
    )
    access_token = await refresh_google_access_token(encrypted_refresh_token)
    calendars = await list_owned_calendars(access_token.access_token)
    return resolved_user_id, calendars


async def discover_and_save_calendars(
    *,
    user_id: UUID | None = None,
    email: str | None = None,
    engine: AsyncEngine | None = None,
) -> CalendarDiscoveryResult:
    resolved_user_id, calendars = await list_owned_calendars_for_user(
        user_id=user_id, email=email, engine=engine
    )
    async with database_connection(commit=True, engine=engine) as connection:
        connection_ids = await upsert_calendar_connections(connection, resolved_user_id, calendars)
        newly_scheduled_ids = await ensure_initial_calendar_sync_jobs(connection, connection_ids)

    return CalendarDiscoveryResult(
        user_id=resolved_user_id,
        connection_ids=connection_ids,
        newly_scheduled_connection_ids=newly_scheduled_ids,
    )
