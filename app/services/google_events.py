from contextlib import AsyncExitStack
from urllib.parse import quote
from uuid import UUID

import httpx
from pydantic import SecretStr, ValidationError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.db import database_connection
from app.repositories.events import apply_google_events_sync, get_calendar_sync_target
from app.schemas.google_events import (
    CalendarEventSyncResult,
    GoogleCalendarEvent,
    GoogleEventsListPage,
)
from app.services.google_calendar import GoogleCalendarError
from app.services.google_oauth import refresh_google_access_token

GOOGLE_CALENDAR_EVENTS_URL = (
    "https://www.googleapis.com/calendar/v3/calendars/{calendar_id}/events"
)


class _SyncTokenExpiredError(Exception):
    pass


async def _fetch_events_page(
    client: httpx.AsyncClient,
    access_token: SecretStr,
    google_calendar_id: str,
    *,
    sync_token: str | None = None,
    page_token: str | None = None,
) -> GoogleEventsListPage:
    url = GOOGLE_CALENDAR_EVENTS_URL.format(calendar_id=quote(google_calendar_id, safe=""))
    params: dict[str, str] = {"singleEvents": "false"}
    if sync_token:
        params["syncToken"] = sync_token
    else:
        params["showDeleted"] = "false"
    if page_token:
        params["pageToken"] = page_token

    headers = {"Authorization": f"Bearer {access_token.get_secret_value()}"}
    try:
        response = await client.get(url, params=params, headers=headers)
        response.raise_for_status()
        return GoogleEventsListPage.model_validate_json(response.content)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 410 and sync_token:
            raise _SyncTokenExpiredError from None
        if exc.response.status_code in (401, 403):
            raise GoogleCalendarError(
                "Google Calendar events permission is missing or expired. Reconnect Google Calendar.",
                status_code=exc.response.status_code,
            ) from None
        raise GoogleCalendarError(
            "Google calendar events request failed",
            status_code=exc.response.status_code,
        ) from None
    except (httpx.RequestError, ValidationError):
        raise GoogleCalendarError("Google calendar events request failed") from None


async def _fetch_all_event_pages(
    client: httpx.AsyncClient,
    access_token: SecretStr,
    google_calendar_id: str,
    *,
    sync_token: str | None = None,
) -> tuple[list[GoogleCalendarEvent], str]:
    events: list[GoogleCalendarEvent] = []
    seen_page_tokens: set[str] = set()
    page_token: str | None = None

    while True:
        page = await _fetch_events_page(
            client,
            access_token,
            google_calendar_id,
            sync_token=sync_token,
            page_token=page_token,
        )
        events.extend(page.items)
        if not page.next_page_token:
            if not page.next_sync_token:
                raise GoogleCalendarError("Google calendar events response omitted nextSyncToken")
            return events, page.next_sync_token
        if page.next_page_token in seen_page_tokens:
            raise GoogleCalendarError("Google calendar events returned a duplicate page token")
        seen_page_tokens.add(page.next_page_token)
        page_token = page.next_page_token


async def fetch_calendar_events(
    access_token: SecretStr,
    google_calendar_id: str,
    sync_token: str | None = None,
    *,
    client: httpx.AsyncClient | None = None,
) -> tuple[list[GoogleCalendarEvent], str, bool]:
    async with AsyncExitStack() as stack:
        http_client = client or await stack.enter_async_context(httpx.AsyncClient(timeout=10))
        if sync_token:
            try:
                events, next_token = await _fetch_all_event_pages(
                    http_client, access_token, google_calendar_id, sync_token=sync_token
                )
                return events, next_token, False
            except _SyncTokenExpiredError:
                pass

        events, next_token = await _fetch_all_event_pages(
            http_client, access_token, google_calendar_id, sync_token=None
        )
        return events, next_token, True


async def prepare_calendar_events_sync(
    calendar_connection_id: UUID,
    *,
    engine: AsyncEngine | None = None,
    client: httpx.AsyncClient | None = None,
) -> tuple[UUID, str, list[GoogleCalendarEvent], str, bool]:
    async with database_connection(engine=engine) as connection:
        target = await get_calendar_sync_target(connection, calendar_connection_id)

    if target is None:
        raise GoogleCalendarError("Calendar connection not found")
    connection_id, google_calendar_id, sync_token, encrypted_refresh_token = target
    if not encrypted_refresh_token:
        raise GoogleCalendarError("User does not have a saved Google refresh token")

    access_token = await refresh_google_access_token(encrypted_refresh_token)
    events, next_sync_token, full_sync = await fetch_calendar_events(
        access_token.access_token,
        google_calendar_id,
        sync_token=sync_token,
        client=client,
    )
    return connection_id, google_calendar_id, events, next_sync_token, full_sync


async def sync_calendar_events(
    calendar_connection_id: UUID,
    *,
    engine: AsyncEngine | None = None,
    client: httpx.AsyncClient | None = None,
) -> CalendarEventSyncResult:
    connection_id, google_calendar_id, events, next_sync_token, full_sync = (
        await prepare_calendar_events_sync(
            calendar_connection_id, engine=engine, client=client
        )
    )

    async with database_connection(commit=True, engine=engine) as connection:
        upserted_count, deleted_count = await apply_google_events_sync(
            connection,
            calendar_connection_id=connection_id,
            events=events,
            next_sync_token=next_sync_token,
            full_sync=full_sync,
        )

    return CalendarEventSyncResult(
        calendar_connection_id=connection_id,
        google_calendar_id=google_calendar_id,
        full_sync=full_sync,
        upserted_count=upserted_count,
        deleted_count=deleted_count,
        sync_token_updated=True,
    )
