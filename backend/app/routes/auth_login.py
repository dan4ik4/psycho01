from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.security import OAuth2PasswordRequestForm
from fastapi_users.router.common import ErrorModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.deps import UserManager, bearer_transport, get_user_manager
from app.core.errors import LoginError
from app.core.rate_limiter import limiter
from app.core.settings import settings
from app.db.deps import get_db
from app.schemas.auth import RefreshRequest, TokenPair
from app.services.auth_session import (
    end_session,
    resolve_access,
    rotate_session,
    start_session,
)

router = APIRouter(prefix="/auth/jwt", tags=["auth"])

login_responses = {
    status.HTTP_400_BAD_REQUEST: {
        "model": ErrorModel,
        "content": {
            "application/json": {
                "examples": {
                    LoginError.USER_NOT_FOUND: {
                        "summary": "No account matches the email",
                        "value": {"detail": LoginError.USER_NOT_FOUND},
                    },
                    LoginError.BAD_PASSWORD: {
                        "summary": "Incorrect password",
                        "value": {"detail": LoginError.BAD_PASSWORD},
                    },
                    LoginError.BAD_CREDENTIALS: {
                        "summary": "Inactive account",
                        "value": {"detail": LoginError.BAD_CREDENTIALS},
                    },
                },
            },
        },
    },
    status.HTTP_429_TOO_MANY_REQUESTS: {
        "description": "Too many login attempts",
    },
}

logout_responses = {
    status.HTTP_401_UNAUTHORIZED: {
        "description": "Missing token or inactive user",
    },
}


def no_cache(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"


@router.post(
    "/login",
    name="auth:jwt.login",
    responses=login_responses,
    response_model=TokenPair,
)
@limiter.limit(settings.AUTH_LOGIN_RATE_LIMIT)
async def login(
    request: Request,
    response: Response,
    credentials: Annotated[OAuth2PasswordRequestForm, Depends()],
    user_manager: Annotated[UserManager, Depends(get_user_manager)],
):
    user = await user_manager.authenticate_for_login(
        credentials.username, credentials.password
    )

    pair = await start_session(user_manager.user_db.session, user)
    no_cache(response)
    await user_manager.on_after_login(user, request, response)
    return pair


@router.post(
    "/refresh",
    name="auth:jwt.refresh",
    response_model=TokenPair,
    responses={
        401: {"model": ErrorModel, "description": "INVALID_REFRESH_TOKEN"},
        429: {"description": "Too many refresh attempts"},
    },
)
@limiter.limit(settings.AUTH_REFRESH_RATE_LIMIT)
async def refresh(
    request: Request,
    response: Response,
    payload: RefreshRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Exchange a refresh token for a new pair without an access token."""
    no_cache(response)
    return await rotate_session(
        db, payload.refresh_token.get_secret_value(), payload.request_id
    )


@router.post(
    "/logout",
    name="auth:jwt.logout",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=logout_responses,
)
async def logout(
    token: Annotated[str | None, Depends(bearer_transport.scheme)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    identity = await resolve_access(db, token)
    if not identity or not identity[0].is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)
    await end_session(db, *identity)
