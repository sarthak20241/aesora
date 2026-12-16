import asyncio
import hashlib
import json
import logging
import time
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from datetime import datetime
from typing import Any
from urllib.parse import quote
from uuid import UUID, uuid4

import httpx
from fastapi import HTTPException
from pydantic import SecretStr, ValidationError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.db import database_connection
from app.repositories.events import (
    get_owned_calendar_credentials,
    get_owned_event,
    list_user_calendars,
    list_user_events,
    soft_delete_single_event,
    upsert_single_google_event,
)
from app.repositories.outbound_operations import (
    OutboundOperationRecord,
    complete_outbound_operation,
    create_outbound_operation,
    fail_outbound_operation,
    lock_outbound_operation_by_key,
    list_incomplete_outbound_operations,
    mark_outbound_operation_google_confirmed,
)
from app.repositories.sync_jobs import acquire_calendar_lease, release_calendar_lease
from app.schemas.events import (
    CalendarConnectionResponse,
    EventCreateRequest,
    EventResponse,
    EventUpdateRequest,
)
from app.schemas.google_events import GoogleCalendarEvent
from app.services.google_oauth import refresh_google_access_token

GOOGLE_CALENDAR_EVENTS_URL = (
    "https://www.googleapis.com/calendar/v3/calendars/{calendar_id}/events"
)
GOOGLE_CALENDAR_EVENT_URL = (
    "https://www.googleapis.com/calendar/v3/calendars/{calendar_id}/events/{event_id}"
)

logger = logging.getLogger(__name__)


def _request_hash(operation_type: str, target_id: UUID, body: dict[str, Any]) -> str:
    canonical = json.dumps(
        {"op": operation_type, "target": str(target_id), "body": body},
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


async def _replay_outbound_operation(
    connection: AsyncConnection, user_id: UUID, key: str | None, request_hash: str
) -> OutboundOperationRecord | None:
    if key is None:
        return None
    operation = await lock_outbound_operation_by_key(connection, user_id=user_id, idempotency_key=key)
    if operation is None:
        return None
    if operation.request_hash != request_hash:
        raise HTTPException(status_code=409, detail="Idempotency-Key already used for a different request")
    if operation.status == "completed":
        return operation
    if operation.status == "failed":
        raise HTTPException(status_code=operation.response_status or 502, detail="The original operation failed")
    raise HTTPException(status_code=409, detail="The original operation is still pending; retry shortly")


async def _record_google_confirmation(engine: AsyncEngine | None, operation_id: UUID) -> None:
    async with database_connection(commit=True, engine=engine) as connection:
        await mark_outbound_operation_google_confirmed(connection, operation_id)


def _google_event_url(google_calendar_id: str, google_event_id: str | None = None) -> str:
    encoded_cal = quote(google_calendar_id, safe="")
    if google_event_id is None:
        return GOOGLE_CALENDAR_EVENTS_URL.format(calendar_id=encoded_cal)
    return GOOGLE_CALENDAR_EVENT_URL.format(
        calendar_id=encoded_cal, event_id=quote(google_event_id, safe="")
    )


def _build_create_payload(
    request: EventCreateRequest,
    *,
    google_event_id: str,
    default_time_zone: str | None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": google_event_id,
        "summary": request.title,
    }
    if request.description is not None:
        payload["description"] = request.description
    if request.location is not None:
        payload["location"] = request.location

    tz = request.time_zone or default_time_zone or "UTC"
    all_day = request.starts_on is not None
    if all_day:
        assert request.starts_on is not None and request.ends_on is not None
        payload["start"] = {"date": request.starts_on.isoformat()}
        payload["end"] = {"date": request.ends_on.isoformat()}
    else:
        assert request.starts_at is not None and request.ends_at is not None
        start_obj: dict[str, Any] = {"dateTime": request.starts_at.isoformat()}
        end_obj: dict[str, Any] = {"dateTime": request.ends_at.isoformat()}
        if tz:
            start_obj["timeZone"] = tz
            end_obj["timeZone"] = tz
        payload["start"] = start_obj
        payload["end"] = end_obj

    if request.recurrence is not None:
        payload["recurrence"] = [request.recurrence.to_rrule(all_day=all_day, time_zone=tz)]
    return payload


def _build_patch_payload(
    request: EventUpdateRequest,
    *,
    existing_event: EventResponse,
    default_time_zone: str | None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    fields = request.model_fields_set

    if "title" in fields:
        payload["summary"] = request.title
    if "description" in fields:
        payload["description"] = request.description
    if "location" in fields:
        payload["location"] = request.location

    tz = request.time_zone or existing_event.time_zone or default_time_zone or "UTC"
    if "starts_on" in fields or "ends_on" in fields:
        assert request.starts_on is not None and request.ends_on is not None
        payload["start"] = {"date": request.starts_on.isoformat(), "dateTime": None, "timeZone": None}
        payload["end"] = {"date": request.ends_on.isoformat(), "dateTime": None, "timeZone": None}
        all_day = True
    elif "starts_at" in fields or "ends_at" in fields:
        assert request.starts_at is not None and request.ends_at is not None
        start_obj: dict[str, Any] = {"dateTime": request.starts_at.isoformat(), "date": None}
        end_obj: dict[str, Any] = {"dateTime": request.ends_at.isoformat(), "date": None}
        if tz:
            start_obj["timeZone"] = tz
            end_obj["timeZone"] = tz
        payload["start"] = start_obj
        payload["end"] = end_obj
        all_day = False
    else:
        all_day = existing_event.starts_on is not None
        if "time_zone" in fields:
            if all_day:
                raise HTTPException(status_code=422, detail="All-day events use calendar dates")
            assert existing_event.starts_at is not None and existing_event.ends_at is not None
            tz = request.time_zone or default_time_zone or "UTC"
            payload["start"] = {"dateTime": existing_event.starts_at.isoformat(), "timeZone": tz}
            payload["end"] = {"dateTime": existing_event.ends_at.isoformat(), "timeZone": tz}

    if "recurrence" in fields:
        payload["recurrence"] = (
            []
            if request.recurrence is None
            else [request.recurrence.to_rrule(all_day=all_day, time_zone=tz)]
        )
        if request.recurrence is not None and not all_day and "start" not in payload and not existing_event.time_zone:
            assert existing_event.starts_at is not None and existing_event.ends_at is not None
            payload["start"] = {"dateTime": existing_event.starts_at.isoformat(), "timeZone": tz}
            payload["end"] = {"dateTime": existing_event.ends_at.isoformat(), "timeZone": tz}
    return payload


async def _fetch_google_event(
    client: httpx.AsyncClient,
    access_token: SecretStr,
    google_calendar_id: str,
    google_event_id: str,
) -> GoogleCalendarEvent | None:
    url = _google_event_url(google_calendar_id, google_event_id)
    headers = {"Authorization": f"Bearer {access_token.get_secret_value()}"}
    try:
        response = await client.get(url, headers=headers)
        if response.status_code in (404, 410):
            return None
        response.raise_for_status()
        return GoogleCalendarEvent.model_validate_json(response.content)
    except httpx.HTTPStatusError:
        raise HTTPException(status_code=502, detail="Google Calendar lookup failed") from None
    except (httpx.RequestError, ValidationError):
        raise HTTPException(status_code=502, detail="Google Calendar lookup failed") from None


async def _google_insert_event(
    client: httpx.AsyncClient,
    access_token: SecretStr,
    google_calendar_id: str,
    payload: dict[str, Any],
) -> GoogleCalendarEvent:
    url = _google_event_url(google_calendar_id)
    headers = {"Authorization": f"Bearer {access_token.get_secret_value()}"}
    try:
        response = await client.post(url, json=payload, headers=headers)
        if response.status_code == 409:
            existing = await _fetch_google_event(
                client, access_token, google_calendar_id, payload["id"]
            )
            if existing is not None and not existing.is_cancelled:
                return existing
        if response.status_code == 400:
            raise HTTPException(status_code=400, detail="Google rejected event payload")
        response.raise_for_status()
        return GoogleCalendarEvent.model_validate_json(response.content)
    except HTTPException:
        raise
    except httpx.HTTPStatusError:
        raise HTTPException(status_code=502, detail="Google Calendar event create failed") from None
    except (httpx.RequestError, ValidationError):
        raise HTTPException(status_code=502, detail="Google Calendar event create failed") from None


async def _handle_etag_precondition_failed(
    client: httpx.AsyncClient,
    access_token: SecretStr,
    *,
    calendar_connection_id: UUID,
    google_calendar_id: str,
    google_event_id: str,
    operation_id: UUID,
    engine: AsyncEngine | None,
) -> HTTPException:
    latest = await _fetch_google_event(client, access_token, google_calendar_id, google_event_id)
    current_event_data: dict[str, Any] | None = None
    async with database_connection(commit=True, engine=engine) as connection:
        if latest is None or latest.is_cancelled:
            await soft_delete_single_event(
                connection,
                calendar_connection_id=calendar_connection_id,
                google_event_id=google_event_id,
            )
        else:
            refreshed = await upsert_single_google_event(
                connection, calendar_connection_id, latest
            )
            current_event_data = refreshed.model_dump(mode="json")
        await fail_outbound_operation(
            connection,
            operation_id,
            error_detail="Event modified concurrently in Google Calendar",
            response_status=409,
        )
    return HTTPException(
        status_code=409,
        detail={
            "message": "Event was modified in Google Calendar; review current_event and retry.",
            "current_event": current_event_data,
        },
    )


async def _google_patch_event(
    client: httpx.AsyncClient,
    access_token: SecretStr,
    *,
    calendar_connection_id: UUID,
    google_calendar_id: str,
    google_event_id: str,
    etag: str | None,
    payload: dict[str, Any],
    operation_id: UUID,
    engine: AsyncEngine | None,
) -> GoogleCalendarEvent:
    url = _google_event_url(google_calendar_id, google_event_id)
    headers = {"Authorization": f"Bearer {access_token.get_secret_value()}"}
    if etag:
        headers["If-Match"] = etag
    try:
        response = await client.patch(url, json=payload, headers=headers)
        if response.status_code == 412:
            raise await _handle_etag_precondition_failed(
                client,
                access_token,
                calendar_connection_id=calendar_connection_id,
                google_calendar_id=google_calendar_id,
                google_event_id=google_event_id,
                operation_id=operation_id,
                engine=engine,
            )
        if response.status_code == 404:
            raise HTTPException(status_code=404, detail="Event no longer exists in Google Calendar")
        if response.status_code == 400:
            raise HTTPException(status_code=400, detail="Google rejected event update")
        response.raise_for_status()
        return GoogleCalendarEvent.model_validate_json(response.content)
    except HTTPException:
        raise
    except httpx.HTTPStatusError:
        raise HTTPException(status_code=502, detail="Google Calendar event update failed") from None
    except (httpx.RequestError, ValidationError):
        raise HTTPException(status_code=502, detail="Google Calendar event update failed") from None


async def _google_delete_event(
    client: httpx.AsyncClient,
    access_token: SecretStr,
    *,
    calendar_connection_id: UUID,
    google_calendar_id: str,
    google_event_id: str,
    etag: str | None,
    operation_id: UUID,
    engine: AsyncEngine | None,
) -> None:
    url = _google_event_url(google_calendar_id, google_event_id)
    headers = {"Authorization": f"Bearer {access_token.get_secret_value()}"}
    if etag:
        headers["If-Match"] = etag
    try:
        response = await client.delete(url, headers=headers)
        if response.status_code == 412:
            raise await _handle_etag_precondition_failed(
                client,
                access_token,
                calendar_connection_id=calendar_connection_id,
                google_calendar_id=google_calendar_id,
                google_event_id=google_event_id,
                operation_id=operation_id,
                engine=engine,
            )
        if response.status_code in (200, 204, 404, 410):
            return
        response.raise_for_status()
    except HTTPException:
        raise
    except httpx.HTTPStatusError:
        raise HTTPException(status_code=502, detail="Google Calendar event delete failed") from None
    except httpx.RequestError:
        raise HTTPException(status_code=502, detail="Google Calendar event delete failed") from None


@asynccontextmanager
async def _calendar_write_lease(
    calendar_connection_id: UUID, *, engine: AsyncEngine | None = None
):
    claim_id: UUID | None = None
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        async with database_connection(commit=True, engine=engine) as connection:
            claim_id = await acquire_calendar_lease(connection, calendar_connection_id)
        if claim_id is not None:
            break
        await asyncio.sleep(0.2)

    if claim_id is None:
        raise HTTPException(status_code=409, detail="Calendar sync is in progress; retry shortly")

    try:
        yield
    finally:
        with suppress(Exception):
            async with database_connection(commit=True, engine=engine) as connection:
                await release_calendar_lease(connection, calendar_connection_id, claim_id)


async def get_owned_calendars(
    user_id: UUID, *, engine: AsyncEngine | None = None
) -> list[CalendarConnectionResponse]:
    async with database_connection(engine=engine) as connection:
        rows = await list_user_calendars(connection, user_id)
    return [
        CalendarConnectionResponse(
            id=cid,
            google_calendar_id=gcal_id,
            title=title,
            time_zone=time_zone,
            is_primary=is_primary,
            synced=synced,
        )
        for cid, gcal_id, title, time_zone, is_primary, synced in rows
    ]


async def get_owned_events(
    user_id: UUID,
    *,
    calendar_connection_id: UUID | None = None,
    starts_after: datetime | None = None,
    ends_before: datetime | None = None,
    engine: AsyncEngine | None = None,
) -> list[EventResponse]:
    async with database_connection(engine=engine) as connection:
        return await list_user_events(
            connection,
            user_id=user_id,
            calendar_connection_id=calendar_connection_id,
            starts_after=starts_after,
            ends_before=ends_before,
        )


async def get_owned_event_by_id(
    user_id: UUID, event_id: UUID, *, engine: AsyncEngine | None = None
) -> EventResponse:
    async with database_connection(engine=engine) as connection:
        row = await get_owned_event(connection, user_id=user_id, event_id=event_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Event not found")
    return row[0]


async def create_event(
    user_id: UUID,
    request: EventCreateRequest,
    *,
    idempotency_key: str | None = None,
    engine: AsyncEngine | None = None,
    client: httpx.AsyncClient | None = None,
) -> EventResponse:
    req_hash = _request_hash(
        "create",
        request.calendar_connection_id,
        request.model_dump(mode="json"),
    )

    async with database_connection(commit=True, engine=engine) as connection:
        replay = await _replay_outbound_operation(connection, user_id, idempotency_key, req_hash)
        if replay is not None:
            return EventResponse.model_validate(replay.response_body)
        creds = await get_owned_calendar_credentials(
            connection,
            user_id=user_id,
            calendar_connection_id=request.calendar_connection_id,
        )
        if creds is None:
            raise HTTPException(status_code=404, detail="Calendar connection not found")
        _, google_calendar_id, default_time_zone, encrypted_refresh_token = creds
        if not encrypted_refresh_token:
            raise HTTPException(status_code=400, detail="Google Calendar is not authorized")

        google_event_id = uuid4().hex
        payload = _build_create_payload(
            request, google_event_id=google_event_id, default_time_zone=default_time_zone
        )
        operation_id = await create_outbound_operation(
            connection,
            user_id=user_id,
            calendar_connection_id=request.calendar_connection_id,
            operation_type="create",
            idempotency_key=idempotency_key,
            request_hash=req_hash,
            target_event_id=None,
            google_event_id=google_event_id,
            expected_etag=None,
            payload=payload,
        )

    access_token = await refresh_google_access_token(encrypted_refresh_token)
    async with _calendar_write_lease(request.calendar_connection_id, engine=engine):
        async with AsyncExitStack() as stack:
            http_client = client or await stack.enter_async_context(httpx.AsyncClient(timeout=10))
            try:
                google_event = await _google_insert_event(
                    http_client, access_token.access_token, google_calendar_id, payload
                )
            except HTTPException as exc:
                if exc.status_code == 400:
                    async with database_connection(commit=True, engine=engine) as connection:
                        await fail_outbound_operation(
                            connection, operation_id, error_detail=str(exc.detail), response_status=400
                        )
                raise

        await _record_google_confirmation(engine, operation_id)
        async with database_connection(commit=True, engine=engine) as connection:
            saved = await upsert_single_google_event(
                connection, request.calendar_connection_id, google_event
            )
            await complete_outbound_operation(
                connection,
                operation_id,
                target_event_id=saved.id,
                response_status=201,
                response_body=saved.model_dump(mode="json"),
            )
            return saved


async def update_event(
    user_id: UUID,
    event_id: UUID,
    request: EventUpdateRequest,
    *,
    idempotency_key: str | None = None,
    engine: AsyncEngine | None = None,
    client: httpx.AsyncClient | None = None,
) -> EventResponse:
    req_hash = _request_hash(
        "update",
        event_id,
        request.model_dump(mode="json", exclude_unset=True),
    )

    async with database_connection(commit=True, engine=engine) as connection:
        replay = await _replay_outbound_operation(connection, user_id, idempotency_key, req_hash)
        if replay is not None:
            return EventResponse.model_validate(replay.response_body)

        row = await get_owned_event(connection, user_id=user_id, event_id=event_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Event not found")
        existing_event, google_calendar_id, default_time_zone, encrypted_refresh_token = row
        if not encrypted_refresh_token:
            raise HTTPException(status_code=400, detail="Google Calendar is not authorized")

        payload = _build_patch_payload(
            request, existing_event=existing_event, default_time_zone=default_time_zone
        )
        if not payload:
            return existing_event

        operation_id = await create_outbound_operation(
            connection,
            user_id=user_id,
            calendar_connection_id=existing_event.calendar_connection_id,
            operation_type="update",
            idempotency_key=idempotency_key,
            request_hash=req_hash,
            target_event_id=existing_event.id,
            google_event_id=existing_event.google_event_id,
            expected_etag=existing_event.etag,
            payload=payload,
        )

    access_token = await refresh_google_access_token(encrypted_refresh_token)
    async with _calendar_write_lease(existing_event.calendar_connection_id, engine=engine):
        async with AsyncExitStack() as stack:
            http_client = client or await stack.enter_async_context(httpx.AsyncClient(timeout=10))
            try:
                google_event = await _google_patch_event(
                    http_client,
                    access_token.access_token,
                    calendar_connection_id=existing_event.calendar_connection_id,
                    google_calendar_id=google_calendar_id,
                    google_event_id=existing_event.google_event_id,
                    etag=existing_event.etag,
                    payload=payload,
                    operation_id=operation_id,
                    engine=engine,
                )
            except HTTPException:
                raise
            except Exception as exc:
                async with database_connection(commit=True, engine=engine) as connection:
                    await fail_outbound_operation(
                        connection, operation_id, error_detail=str(exc), response_status=502
                    )
                raise

        await _record_google_confirmation(engine, operation_id)
        async with database_connection(commit=True, engine=engine) as connection:
            saved = await upsert_single_google_event(
                connection, existing_event.calendar_connection_id, google_event
            )
            await complete_outbound_operation(
                connection,
                operation_id,
                target_event_id=saved.id,
                response_status=200,
                response_body=saved.model_dump(mode="json"),
            )
            return saved


async def delete_event(
    user_id: UUID,
    event_id: UUID,
    *,
    idempotency_key: str | None = None,
    engine: AsyncEngine | None = None,
    client: httpx.AsyncClient | None = None,
) -> None:
    req_hash = _request_hash("delete", event_id, {})

    async with database_connection(commit=True, engine=engine) as connection:
        if await _replay_outbound_operation(connection, user_id, idempotency_key, req_hash) is not None:
            return

        row = await get_owned_event(connection, user_id=user_id, event_id=event_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Event not found")
        existing_event, google_calendar_id, _, encrypted_refresh_token = row
        if not encrypted_refresh_token:
            raise HTTPException(status_code=400, detail="Google Calendar is not authorized")

        operation_id = await create_outbound_operation(
            connection,
            user_id=user_id,
            calendar_connection_id=existing_event.calendar_connection_id,
            operation_type="delete",
            idempotency_key=idempotency_key,
            request_hash=req_hash,
            target_event_id=existing_event.id,
            google_event_id=existing_event.google_event_id,
            expected_etag=existing_event.etag,
            payload=None,
        )

    access_token = await refresh_google_access_token(encrypted_refresh_token)
    async with _calendar_write_lease(existing_event.calendar_connection_id, engine=engine):
        async with AsyncExitStack() as stack:
            http_client = client or await stack.enter_async_context(httpx.AsyncClient(timeout=10))
            await _google_delete_event(
                http_client,
                access_token.access_token,
                calendar_connection_id=existing_event.calendar_connection_id,
                google_calendar_id=google_calendar_id,
                google_event_id=existing_event.google_event_id,
                etag=existing_event.etag,
                operation_id=operation_id,
                engine=engine,
            )

        await _record_google_confirmation(engine, operation_id)
        async with database_connection(commit=True, engine=engine) as connection:
            await soft_delete_single_event(
                connection,
                calendar_connection_id=existing_event.calendar_connection_id,
                google_event_id=existing_event.google_event_id,
            )
            await complete_outbound_operation(
                connection,
                operation_id,
                target_event_id=existing_event.id,
                response_status=204,
                response_body=None,
            )


async def recover_incomplete_outbound_operations(
    *,
    engine: AsyncEngine | None = None,
    older_than_seconds: int = 15,
    client: httpx.AsyncClient | None = None,
) -> int:
    async with database_connection(engine=engine) as connection:
        incomplete = await list_incomplete_outbound_operations(
            connection, older_than_seconds=older_than_seconds
        )

    recovered = 0
    for op, google_calendar_id, encrypted_refresh_token in incomplete:
        if not encrypted_refresh_token:
            continue
        try:
            access_token = await refresh_google_access_token(encrypted_refresh_token)
            async with _calendar_write_lease(op.calendar_connection_id, engine=engine):
                async with AsyncExitStack() as stack:
                    http_client = client or await stack.enter_async_context(
                        httpx.AsyncClient(timeout=10)
                    )
                    google_event = await _fetch_google_event(
                        http_client,
                        access_token.access_token,
                        google_calendar_id,
                        op.google_event_id,
                    )

                async with database_connection(commit=True, engine=engine) as connection:
                    if op.operation_type == "delete":
                        if google_event is None or google_event.is_cancelled:
                            await soft_delete_single_event(
                                connection,
                                calendar_connection_id=op.calendar_connection_id,
                                google_event_id=op.google_event_id,
                            )
                            await complete_outbound_operation(
                                connection,
                                op.id,
                                target_event_id=op.target_event_id,
                                response_status=204,
                                response_body=None,
                            )
                            recovered += 1
                        else:
                            await fail_outbound_operation(
                                connection,
                                op.id,
                                error_detail="Delete not confirmed by Google",
                                response_status=409,
                            )
                    else:
                        if google_event is not None and not google_event.is_cancelled and (
                            op.status == "google_confirmed" or op.operation_type == "create"
                        ):
                            saved = await upsert_single_google_event(
                                connection, op.calendar_connection_id, google_event
                            )
                            status = 201 if op.operation_type == "create" else 200
                            await complete_outbound_operation(
                                connection,
                                op.id,
                                target_event_id=saved.id,
                                response_status=status,
                                response_body=saved.model_dump(mode="json"),
                            )
                            recovered += 1
                        else:
                            await fail_outbound_operation(
                                connection,
                                op.id,
                                error_detail="Incomplete write not confirmed by Google",
                                response_status=502,
                            )
        except Exception as exc:
            logger.warning(
                "Outbound recovery failed operation_id=%s error=%s",
                op.id,
                getattr(exc, "detail", type(exc).__name__),
            )
    return recovered
