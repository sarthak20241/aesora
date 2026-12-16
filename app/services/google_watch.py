import logging
import os
from contextlib import AsyncExitStack, suppress
from datetime import datetime, timezone
from secrets import compare_digest, token_urlsafe
from urllib.parse import quote
from uuid import uuid4

import httpx
from fastapi import HTTPException
from pydantic import SecretStr, ValidationError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.db import database_connection
from app.repositories.sync_jobs import mark_calendar_sync_due
from app.repositories.watch_channels import (
    activate_watch_channel,
    create_pending_watch_channel,
    delete_pending_watch_channel,
    get_connections_needing_watch,
    get_watch_channel_by_id,
)
from app.schemas.google_watch import GoogleWatchResponse
from app.services.google_calendar import GoogleCalendarError
from app.services.google_oauth import refresh_google_access_token

GOOGLE_EVENTS_WATCH_URL = (
    "https://www.googleapis.com/calendar/v3/calendars/{calendar_id}/events/watch"
)
GOOGLE_CHANNELS_STOP_URL = "https://www.googleapis.com/calendar/v3/channels/stop"

logger = logging.getLogger(__name__)


def configured_webhook_url() -> str | None:
    url = os.getenv("GOOGLE_WEBHOOK_URL", "").strip()
    if url.startswith("https://"):
        return url
    return None


async def register_google_watch_channel(
    access_token: SecretStr,
    google_calendar_id: str,
    *,
    channel_id: str,
    verification_token: str,
    webhook_url: str,
    client: httpx.AsyncClient | None = None,
) -> GoogleWatchResponse:
    url = GOOGLE_EVENTS_WATCH_URL.format(calendar_id=quote(google_calendar_id, safe=""))
    headers = {"Authorization": f"Bearer {access_token.get_secret_value()}"}
    payload = {
        "id": channel_id,
        "type": "web_hook",
        "address": webhook_url,
        "token": verification_token,
    }
    try:
        async with AsyncExitStack() as stack:
            http_client = client or await stack.enter_async_context(httpx.AsyncClient(timeout=10))
            response = await http_client.post(url, json=payload, headers=headers)
            response.raise_for_status()
            return GoogleWatchResponse.model_validate_json(response.content)
    except httpx.HTTPStatusError as exc:
        raise GoogleCalendarError(
            "Google watch registration failed",
            status_code=exc.response.status_code,
        ) from None
    except (httpx.RequestError, ValidationError):
        raise GoogleCalendarError("Google watch registration failed") from None


async def stop_google_watch_channel(
    access_token: SecretStr,
    *,
    channel_id: str,
    resource_id: str,
    client: httpx.AsyncClient | None = None,
) -> None:
    headers = {"Authorization": f"Bearer {access_token.get_secret_value()}"}
    payload = {"id": channel_id, "resourceId": resource_id}
    with suppress(httpx.HTTPError):
        async with AsyncExitStack() as stack:
            http_client = client or await stack.enter_async_context(httpx.AsyncClient(timeout=10))
            await http_client.post(GOOGLE_CHANNELS_STOP_URL, json=payload, headers=headers)


async def ensure_watch_channels(
    *,
    engine: AsyncEngine | None = None,
    webhook_url: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> int:
    target_url = webhook_url or configured_webhook_url()
    if not target_url:
        return 0

    async with database_connection(engine=engine) as connection:
        due_connections = await get_connections_needing_watch(connection)

    activated = 0
    for calendar_connection_id, google_calendar_id, encrypted_refresh_token in due_connections:
        channel_id = str(uuid4())
        verification_token = token_urlsafe(32)
        try:
            access_token = await refresh_google_access_token(encrypted_refresh_token)
            async with database_connection(commit=True, engine=engine) as connection:
                await create_pending_watch_channel(
                    connection,
                    calendar_connection_id=calendar_connection_id,
                    channel_id=channel_id,
                    verification_token=verification_token,
                )
            try:
                watch = await register_google_watch_channel(
                    access_token.access_token,
                    google_calendar_id,
                    channel_id=channel_id,
                    verification_token=verification_token,
                    webhook_url=target_url,
                    client=client,
                )
            except Exception:
                async with database_connection(commit=True, engine=engine) as connection:
                    await delete_pending_watch_channel(connection, channel_id)
                raise

            async with database_connection(commit=True, engine=engine) as connection:
                old_channels = await activate_watch_channel(
                    connection,
                    calendar_connection_id=calendar_connection_id,
                    channel_id=channel_id,
                    resource_id=watch.resource_id,
                    expires_at=watch.expires_at,
                )
            for old_channel_id, old_resource_id in old_channels:
                await stop_google_watch_channel(
                    access_token.access_token,
                    channel_id=old_channel_id,
                    resource_id=old_resource_id,
                    client=client,
                )
            activated += 1
            logger.info(
                "Activated watch channel connection_id=%s channel_id=%s",
                calendar_connection_id,
                channel_id,
            )
        except Exception as exc:
            detail = getattr(exc, "detail", type(exc).__name__)
            logger.warning(
                "Watch channel setup failed connection_id=%s error=%s",
                calendar_connection_id,
                detail,
            )

    return activated


async def handle_google_calendar_webhook(
    *,
    channel_id: str,
    channel_token: str,
    resource_id: str,
    resource_state: str,
    engine: AsyncEngine | None = None,
) -> None:
    if not channel_id or not channel_token:
        raise HTTPException(status_code=400, detail="Missing Google watch channel headers")

    async with database_connection(commit=True, engine=engine) as connection:
        watch = await get_watch_channel_by_id(connection, channel_id)
        if watch is None:
            raise HTTPException(status_code=404, detail="Unknown watch channel")

        calendar_connection_id, expected_token, expected_resource_id, status, expires_at = watch
        if status not in ("pending", "active"):
            raise HTTPException(status_code=404, detail="Inactive watch channel")
        if expires_at is not None and expires_at <= datetime.now(timezone.utc):
            raise HTTPException(status_code=404, detail="Expired watch channel")
        if not compare_digest(channel_token.encode(), expected_token.encode()):
            raise HTTPException(status_code=403, detail="Invalid watch channel token")
        if expected_resource_id is not None and (
            not resource_id or not compare_digest(resource_id.encode(), expected_resource_id.encode())
        ):
            raise HTTPException(status_code=403, detail="Invalid watch resource")

        if resource_state != "sync":
            await mark_calendar_sync_due(connection, calendar_connection_id)
