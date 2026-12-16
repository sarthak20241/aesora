import base64
import hashlib
import hmac
import json
import os
import time
from uuid import UUID

from fastapi import Depends, HTTPException, Request
from fastapi.security import APIKeyCookie, HTTPAuthorizationCredentials, HTTPBearer

SESSION_COOKIE = "aesora_session"
SESSION_TTL_SECONDS = 60 * 60 * 24 * 7

_cookie_scheme = APIKeyCookie(name=SESSION_COOKIE, auto_error=False)
_bearer_scheme = HTTPBearer(auto_error=False)


def _session_signing_key() -> bytes:
    secret = os.getenv("APP_SESSION_SECRET", "").strip()
    if secret:
        return secret.encode()
    encryption_key = os.getenv("GOOGLE_TOKEN_ENCRYPTION_KEY", "").strip()
    if not encryption_key:
        raise HTTPException(status_code=503, detail="Session signing is not configured")
    return hmac.new(encryption_key.encode(), b"aesora-session-v1", hashlib.sha256).digest()


def _b64_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _b64_decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


def create_session_token(user_id: UUID, *, ttl_seconds: int = SESSION_TTL_SECONDS) -> str:
    payload = {"sub": str(user_id), "exp": int(time.time()) + ttl_seconds}
    encoded_payload = _b64_encode(json.dumps(payload, separators=(",", ":")).encode())
    signature = hmac.new(
        _session_signing_key(), encoded_payload.encode(), hashlib.sha256
    ).digest()
    return f"{encoded_payload}.{_b64_encode(signature)}"


def verify_session_token(token: str) -> UUID:
    parts = token.split(".")
    if len(parts) != 2:
        raise HTTPException(status_code=401, detail="Invalid authentication session")
    encoded_payload, encoded_sig = parts
    expected_sig = hmac.new(
        _session_signing_key(), encoded_payload.encode(), hashlib.sha256
    ).digest()
    try:
        provided_sig = _b64_decode(encoded_sig)
        if not hmac.compare_digest(provided_sig, expected_sig):
            raise ValueError("Signature mismatch")
        payload = json.loads(_b64_decode(encoded_payload))
        if int(payload["exp"]) <= int(time.time()):
            raise ValueError("Expired session")
        return UUID(payload["sub"])
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        raise HTTPException(status_code=401, detail="Invalid or expired authentication session") from None


def get_current_user_id(
    request: Request,
    bearer: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    cookie_token: str | None = Depends(_cookie_scheme),
) -> UUID:
    token = bearer.credentials if bearer else cookie_token or request.cookies.get(SESSION_COOKIE)
    if not token:
        raise HTTPException(status_code=401, detail="Authentication required")
    return verify_session_token(token)
