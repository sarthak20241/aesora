from uuid import UUID

from fastapi import APIRouter, Depends

from app.schemas.events import CalendarConnectionResponse
from app.services.auth import get_current_user_id
from app.services.events_crud import get_owned_calendars

router = APIRouter(prefix="/calendars", tags=["Calendars"])


@router.get("", response_model=list[CalendarConnectionResponse])
async def list_calendars(
    user_id: UUID = Depends(get_current_user_id),
) -> list[CalendarConnectionResponse]:
    return await get_owned_calendars(user_id)
