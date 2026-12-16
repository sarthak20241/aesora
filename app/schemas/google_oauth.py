from pydantic import BaseModel, Field, SecretStr


class GoogleTokens(BaseModel):
    id_token: str
    refresh_token: str | None = None
    scope: str | None = None


class GoogleAccessToken(BaseModel):
    access_token: SecretStr
    expires_in: int = Field(gt=0)


class GoogleIdentity(BaseModel):
    sub: str
    email: str
    email_verified: bool
    nonce: str
    name: str | None = None
