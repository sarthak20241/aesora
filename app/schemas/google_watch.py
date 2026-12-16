from datetime import datetime, timezone

from pydantic import BaseModel, Field


class GoogleWatchResponse(BaseModel):
    id: str
    resource_id: str = Field(alias="resourceId")
    expiration: int | str | None = None

    @property
    def expires_at(self) -> datetime | None:
        if self.expiration is None:
            return None
        return datetime.fromtimestamp(int(self.expiration) / 1000, tz=timezone.utc)
