from fastapi import FastAPI

from app.routers.calendars import router as calendars_router
from app.routers.events import router as events_router
from app.routers.google_oauth import router as google_oauth_router
from app.routers.google_webhooks import router as google_webhooks_router

app = FastAPI(title="Aesora Calendar API")
app.include_router(google_oauth_router)
app.include_router(google_webhooks_router)
app.include_router(calendars_router)
app.include_router(events_router)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}
