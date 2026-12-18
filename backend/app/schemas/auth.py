from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, SecretStr


class RefreshRequest(BaseModel):
    refresh_token: SecretStr
    request_id: UUID | None = Field(
        default=None,
        description="New UUID per rotation. Reuse it only to retry a lost response within 60 seconds.",
    )


class TokenPair(BaseModel):
    access_token: str = Field(repr=False)
    token_type: Literal["bearer"] = "bearer"
    expires_in: int = Field(description="Access token lifetime in seconds")
    refresh_token: str = Field(repr=False)
    refresh_expires_in: int = Field(description="Remaining refresh lifetime in seconds")
