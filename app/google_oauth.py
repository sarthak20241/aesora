import os
from secrets import token_urlsafe
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, HTTPException
from fastapi.responses import RedirectResponse

router = APIRouter(prefix="/auth/google", tags=["Google OAuth"])

GOOGLE_AUTHORIZATION_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_SCOPES = (
    "openid",
    "email",
    "profile",
    "https://www.googleapis.com/auth/calendar.events.owned",
)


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
    for name, value in (("google_oauth_state", state), ("google_oauth_nonce", nonce)):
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
