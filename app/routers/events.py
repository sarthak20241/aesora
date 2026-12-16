from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Response

from app.schemas.events import EventCreateRequest, EventResponse, EventUpdateRequest
from app.services.auth import get_current_user_id
from app.services.events_crud import (
    create_event,
    delete_event,
    get_owned_event_by_id,
    get_owned_events,
    update_event,
)

router = APIRouter(prefix="/events", tags=["Events"])


@router.get("", response_model=list[EventResponse])
async def list_events(
    calendar_connection_id: UUID | None = Query(default=None),
    starts_after: datetime | None = Query(default=None),
    ends_before: datetime | None = Query(default=None),
    user_id: UUID = Depends(get_current_user_id),
) -> list[EventResponse]:
    return await get_owned_events(
        user_id,
        calendar_connection_id=calendar_connection_id,
        starts_after=starts_after,
        ends_before=ends_before,
    )


@router.get("/{event_id}", response_model=EventResponse)
async def get_event(
    event_id: UUID,
    user_id: UUID = Depends(get_current_user_id),
) -> EventResponse:
    return await get_owned_event_by_id(user_id, event_id)


@router.post("", response_model=EventResponse, status_code=201)
async def create_event_endpoint(
    body: EventCreateRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user_id: UUID = Depends(get_current_user_id),
) -> EventResponse:
    return await create_event(user_id, body, idempotency_key=idempotency_key)


@router.patch("/{event_id}", response_model=EventResponse)
async def update_event_endpoint(
    event_id: UUID,
    body: EventUpdateRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user_id: UUID = Depends(get_current_user_id),
) -> EventResponse:
    return await update_event(user_id, event_id, body, idempotency_key=idempotency_key)


@router.delete("/{event_id}", status_code=204)
async def delete_event_endpoint(
    event_id: UUID,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user_id: UUID = Depends(get_current_user_id),
) -> Response:
    await delete_event(user_id, event_id, idempotency_key=idempotency_key)
    return Response(status_code=204)
