from fastapi import APIRouter, Header, Response

from app.services.google_watch import handle_google_calendar_webhook

router = APIRouter(prefix="/webhooks/google", tags=["Google Webhooks"])


@router.post("/calendar", status_code=204)
async def google_calendar_webhook(
    channel_id: str = Header(default="", alias="X-Goog-Channel-ID"),
    channel_token: str = Header(default="", alias="X-Goog-Channel-Token"),
    resource_id: str = Header(default="", alias="X-Goog-Resource-ID"),
    resource_state: str = Header(default="", alias="X-Goog-Resource-State"),
) -> Response:
    await handle_google_calendar_webhook(
        channel_id=channel_id,
        channel_token=channel_token,
        resource_id=resource_id,
        resource_state=resource_state,
    )
    return Response(status_code=204)
