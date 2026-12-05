import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response, status
from fastapi_users.manager import BaseUserManager
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.deps import current_active_user, get_user_manager
from app.core.rate_limiter import limiter
from app.core.settings import settings
from app.db.deps import get_db
from app.models.user import User
from app.schemas.account_deletion import (
    AccountDeletionConfirmation,
    AccountDeletionPolicy,
    AccountDeletionReceipt,
    AccountDeletionStatus,
)
from app.services.account_deletion import (
    policy_for_user,
    receipt_status,
    request_by_password,
)

router = APIRouter(tags=["Account deletion"])
NO_CACHE = {"Cache-Control": "no-store"}
PREFIX = "/users/me/deletion-requests"


@router.get(
    "/users/me/deletion-policy",
    response_model=AccountDeletionPolicy,
    description="Preview the current retention policy, upcoming affected bookings and known store renewal state.",
)
async def deletion_policy(
    user: Annotated[User, Depends(current_active_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    return await policy_for_user(db, user)


@router.post(
    PREFIX,
    response_model=AccountDeletionStatus,
    status_code=status.HTTP_202_ACCEPTED,
    responses={403: {"description": "Incorrect or changed password"}},
    description=(
        "Reconfirm with the current password. Access ends immediately. "
        "Save the returned receipt to check asynchronous deletion after signing out."
    ),
)
@limiter.limit(settings.AUTH_LOGIN_RATE_LIMIT)
async def submit_deletion(
    request: Request,
    response: Response,
    data: AccountDeletionConfirmation,
    user: Annotated[User, Depends(current_active_user)],
    manager: Annotated[BaseUserManager[User, uuid.UUID], Depends(get_user_manager)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    response.headers.update(NO_CACHE)
    return await request_by_password(
        db, user.id, data.password.get_secret_value(), manager.password_helper
    )


@router.post(
    f"{PREFIX}/status",
    response_model=AccountDeletionStatus,
    responses={404: {"description": "Unknown or expired deletion receipt"}},
    description=(
        "No access token is required. The private receipt only returns deletion status "
        "and dates. It expires 30 days after completion."
    ),
)
@limiter.limit("30/minute")
async def get_deletion_status(
    request: Request,
    response: Response,
    data: AccountDeletionReceipt,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    response.headers.update(NO_CACHE)
    return await receipt_status(db, data.receipt)
