import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, SecretStr


class AccountDeletionConfirmation(BaseModel):
    password: SecretStr = Field(min_length=1, max_length=1024)


class AccountDeletionReceipt(BaseModel):
    receipt: uuid.UUID


class AccountDeletionStatus(AccountDeletionReceipt):
    status: Literal["pending", "completed"]
    requested_at: datetime
    completed_at: datetime | None


class AccountDeletionPolicy(BaseModel):
    financial_retention_days: int
    upcoming_bookings: int
    store_subscription_renews: bool
