import os
from contextlib import suppress
from functools import partial
from secrets import compare_digest
from uuid import UUID

import httpx
from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import Request as GoogleRequest
from google.oauth2.id_token import verify_oauth2_token
from pydantic import BaseModel, ValidationError
from sqlalchemy import func
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool

from app.db import database_connection
from app.models import User
from app.repositories.sync_jobs import enqueue_account_discovery
from app.schemas.google_oauth import GoogleAccessToken, GoogleIdentity, GoogleTokens

GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"


async def request_google_token[TokenResponse: BaseModel](
    form: dict[str, str], schema: type[TokenResponse], *, invalid_grant_detail: str
) -> TokenResponse:
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.post(GOOGLE_TOKEN_URL, data=form)
            response.raise_for_status()
            return schema.model_validate_json(response.content)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 400:
            with suppress(ValueError):
                error = exc.response.json()
                if isinstance(error, dict) and error.get("error") == "invalid_grant":
                    raise HTTPException(status_code=400, detail=invalid_grant_detail) from None
        raise HTTPException(status_code=502, detail="Google token exchange failed") from None
    except (httpx.RequestError, ValidationError):
        raise HTTPException(status_code=502, detail="Google token exchange failed") from None


async def exchange_google_code(
    code: str, client_id: str, client_secret: str, redirect_uri: str
) -> GoogleTokens:
    return await request_google_token(
        {
            "code": code,
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        },
        GoogleTokens,
        invalid_grant_detail="Google authorization code expired or was used",
    )


def google_token_cipher(encryption_key: str) -> Fernet:
    try:
        return Fernet(encryption_key)
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=503, detail="Google token encryption is not configured"
        ) from None


async def refresh_google_access_token(encrypted_refresh_token: str) -> GoogleAccessToken:
    client_id = os.getenv("GOOGLE_CLIENT_ID")
    client_secret = os.getenv("GOOGLE_CLIENT_SECRET")
    encryption_key = os.getenv("GOOGLE_TOKEN_ENCRYPTION_KEY")
    if not client_id or not client_secret or not encryption_key:
        raise HTTPException(status_code=503, detail="Google token refresh is not configured")

    try:
        refresh_token = google_token_cipher(encryption_key).decrypt(encrypted_refresh_token.encode())
    except InvalidToken:
        raise HTTPException(
            status_code=503, detail="Saved Google token could not be decrypted"
        ) from None

    return await request_google_token(
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token.decode(),
            "grant_type": "refresh_token",
        },
        GoogleAccessToken,
        invalid_grant_detail="Google authorization expired or was revoked. Reconnect Google Calendar.",
    )


async def verify_google_identity(id_token: str, client_id: str, nonce: str) -> GoogleIdentity:
    try:
        request = partial(GoogleRequest(), timeout=10)
        claims = await run_in_threadpool(verify_oauth2_token, id_token, request, audience=client_id)
        identity = GoogleIdentity.model_validate(claims)
    except (GoogleAuthError, ValueError):
        raise HTTPException(status_code=502, detail="Google identity verification failed") from None

    if not identity.email_verified or not compare_digest(identity.nonce.encode(), nonce.encode()):
        raise HTTPException(status_code=400, detail="Google identity could not be confirmed")
    return identity


async def save_google_profile(identity: GoogleIdentity, encrypted_token: str | None) -> UUID:
    user = insert(User).values(
        email=identity.email,
        display_name=identity.name or identity.email,
        google_subject=identity.sub,
        google_refresh_token_encrypted=encrypted_token,
    )
    upsert = user.on_conflict_do_update(
        index_elements=[User.google_subject],
        set_={
            "email": user.excluded.email,
            "display_name": user.excluded.display_name,
            "google_refresh_token_encrypted": func.coalesce(
                user.excluded.google_refresh_token_encrypted, User.google_refresh_token_encrypted
            ),
        },
    ).returning(User.id, User.google_refresh_token_encrypted.is_not(None))

    try:
        async with database_connection(commit=True) as connection:
            user_id, has_refresh_token = (await connection.execute(upsert)).one()
            if not has_refresh_token:
                raise HTTPException(status_code=400, detail="Google did not grant offline access")
            await enqueue_account_discovery(connection, user_id)
            return user_id
    except IntegrityError as exc:
        if getattr(exc.orig, "sqlstate", None) != "23505":
            raise
        raise HTTPException(status_code=409, detail="An Aesora profile already uses this email") from None
