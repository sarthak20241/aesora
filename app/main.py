from fastapi import FastAPI

from app.google_oauth import router as google_oauth_router

app = FastAPI(title="Aesora Calendar API")
app.include_router(google_oauth_router)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}
