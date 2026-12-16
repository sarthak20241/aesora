import os
from secrets import compare_digest, token_urlsafe
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import RedirectResponse

from app.services.auth import SESSION_COOKIE, SESSION_TTL_SECONDS, create_session_token
from app.services.google_oauth import (
    exchange_google_code,
    google_token_cipher,
    save_google_profile,
    verify_google_identity,
)

router = APIRouter(prefix="/auth/google", tags=["Google OAuth"])

GOOGLE_AUTHORIZATION_URL = "https://accounts.google.com/o/oauth2/v2/auth"
CALENDAR_EVENTS_SCOPE = "https://www.googleapis.com/auth/calendar.events.owned"
CALENDAR_LIST_SCOPE = "https://www.googleapis.com/auth/calendar.calendarlist.readonly"
REQUIRED_CALENDAR_SCOPES = (
    CALENDAR_EVENTS_SCOPE,
    CALENDAR_LIST_SCOPE,
)
GOOGLE_SCOPES = (
    "openid",
    "email",
    "profile",
    *REQUIRED_CALENDAR_SCOPES,
)
STATE_COOKIE = "google_oauth_state"
NONCE_COOKIE = "google_oauth_nonce"


@router.get("/connect", response_class=RedirectResponse, status_code=302)
async def connect_google() -> RedirectResponse:
    client_id = os.getenv("GOOGLE_CLIENT_ID")
    redirect_uri = os.getenv("GOOGLE_REDIRECT_URI")
    if not client_id or not redirect_uri:
        raise HTTPException(status_code=503, detail="Google OAuth is not configured")

    state = token_urlsafe(32)
    nonce = token_urlsafe(32)
    query = urlencode(
        {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(GOOGLE_SCOPES),
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
            "nonce": nonce,
        }
    )
    response = RedirectResponse(
        f"{GOOGLE_AUTHORIZATION_URL}?{query}",
        status_code=302,
        headers={"Cache-Control": "no-store"},
    )
    callback = urlsplit(redirect_uri)
    for name, value in ((STATE_COOKIE, state), (NONCE_COOKIE, nonce)):
        response.set_cookie(
            name,
            value,
            max_age=600,
            path=callback.path,
            secure=callback.scheme == "https",
            httponly=True,
            samesite="lax",
        )

    return response


@router.get("/callback")
async def google_callback(
    request: Request,
    response: Response,
    state: str = "",
    code: str = "",
    error: str = "",
) -> dict[str, str]:
    expected_state = request.cookies.get(STATE_COOKIE, "")
    nonce = request.cookies.get(NONCE_COOKIE, "")
    if not state or not nonce or not compare_digest(state.encode(), expected_state.encode()):
        raise HTTPException(status_code=400, detail="Invalid or expired Google OAuth request")
    if error or not code:
        raise HTTPException(status_code=400, detail="Google authorization was not completed")

    client_id = os.getenv("GOOGLE_CLIENT_ID")
    client_secret = os.getenv("GOOGLE_CLIENT_SECRET")
    redirect_uri = os.getenv("GOOGLE_REDIRECT_URI")
    encryption_key = os.getenv("GOOGLE_TOKEN_ENCRYPTION_KEY")
    if not client_id or not client_secret or not redirect_uri or not encryption_key:
        raise HTTPException(status_code=503, detail="Google OAuth callback is not configured")
    if not os.getenv("DATABASE_URL"):
        raise HTTPException(status_code=503, detail="Database connection is not configured")

    cipher = google_token_cipher(encryption_key)
    tokens = await exchange_google_code(code, client_id, client_secret, redirect_uri)
    if tokens.scope is not None:
        granted_scopes = set(tokens.scope.split())
        if not set(REQUIRED_CALENDAR_SCOPES).issubset(granted_scopes):
            raise HTTPException(status_code=403, detail="Google Calendar access was not granted")

    identity = await verify_google_identity(tokens.id_token, client_id, nonce)
    encrypted_token = None
    if tokens.refresh_token:
        encrypted_token = cipher.encrypt(tokens.refresh_token.encode()).decode()
    user_id = await save_google_profile(identity, encrypted_token)
    session_token = create_session_token(user_id)

    callback = urlsplit(redirect_uri)
    for name in (STATE_COOKIE, NONCE_COOKIE):
        response.delete_cookie(
            name, path=callback.path, secure=callback.scheme == "https", httponly=True
        )
    response.set_cookie(
        SESSION_COOKIE,
        session_token,
        max_age=SESSION_TTL_SECONDS,
        path="/",
        secure=callback.scheme == "https",
        httponly=True,
        samesite="lax",
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return {"status": "authorized"}
