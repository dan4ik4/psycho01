import uuid
from html import escape
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import Depends, HTTPException, status
from fastapi_users import FastAPIUsers, exceptions
from fastapi_users.authentication import (
    AuthenticationBackend,
    BearerTransport,
    JWTStrategy,
)
from fastapi_users.jwt import SecretType
from fastapi_users.manager import BaseUserManager, UUIDIDMixin
from fastapi_users_db_sqlalchemy import SQLAlchemyUserDatabase
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from app.core.email import normalize_email
from app.core.errors import LoginError
from app.core.mailer import send_email
from app.core.settings import settings
from app.db.deps import get_db
from app.models.user import User


# -------- user db --------
async def get_user_db(session: AsyncSession = Depends(get_db)):
    yield SQLAlchemyUserDatabase(session, User)


# -------- user manager --------
class UserManager(UUIDIDMixin, BaseUserManager[User, uuid.UUID]):
    reset_password_token_secret: SecretType = settings.JWT_SECRET
    verification_token_secret: SecretType = settings.JWT_SECRET

    async def authenticate_for_login(self, email: str, password: str) -> User:
        try:
            user = await self.get_by_email(normalize_email(email))
        except exceptions.UserNotExists:
            raise LoginError(LoginError.USER_NOT_FOUND) from None

        if not user.is_active:
            raise LoginError(LoginError.BAD_CREDENTIALS)

        verified, updated_hash = self.password_helper.verify_and_update(
            password, user.hashed_password
        )
        if not verified:
            raise LoginError(LoginError.BAD_PASSWORD)
        if updated_hash is not None:
            await self.user_db.update(user, {"hashed_password": updated_hash})

        return user

    async def on_after_register(self, user: User, request: Request | None = None):
        return

    async def on_after_forgot_password(
        self, user: User, token: str, request: Request | None = None
    ):
        parts = urlsplit(settings.PASSWORD_RESET_URL)
        query = [(k, v) for k, v in parse_qsl(parts.query) if k != "token"]
        query.append(("token", token))
        reset_link = urlunsplit(
            (parts.scheme, parts.netloc, parts.path, urlencode(query), "")
        )

        reset_link_html = escape(reset_link)
        footer = (
            f"Ссылка действует {self.reset_password_token_lifetime_seconds // 60} минут. "
            "Если вы не запрашивали сброс, просто проигнорируйте письмо."
        )
        await send_email(
            to=user.email,
            subject="Сброс пароля",
            text=(
                "Чтобы сбросить пароль, перейдите по ссылке:\n\n"
                f"{reset_link}\n\n"
                f"{footer}"
            ),
            html=(
                "<p>Чтобы сбросить пароль, нажмите кнопку ниже.</p>"
                f'<p><a href="{reset_link_html}" '
                'style="display:inline-block;padding:12px 20px;'
                'background-color:#2f5b49;color:#fff;text-decoration:none;'
                'font-weight:bold;border-radius:8px">'
                "Сменить пароль в Oakle</a></p>"
                "<p>Если кнопка не открывается, скопируйте ссылку:<br>"
                f'<a href="{reset_link_html}">{reset_link_html}</a></p>'
                f"<p>{footer}</p>"
            ),
        )

    async def validate_password(
        self,
        password: str,
        user: User | None = None,
    ) -> None:
        if len(password) < 8:
            raise exceptions.InvalidPasswordException(
                reason="Password should be at least 8 characters",
            )


async def get_user_manager(user_db=Depends(get_user_db)):
    yield UserManager(user_db)


# -------- auth backend --------
bearer_transport = BearerTransport(tokenUrl="/api/v1/auth/jwt/login")


def get_jwt_strategy() -> JWTStrategy:
    return JWTStrategy(secret=settings.JWT_SECRET, lifetime_seconds=60 * 60 * 24)


auth_backend = AuthenticationBackend(
    name="jwt",
    transport=bearer_transport,
    get_strategy=get_jwt_strategy,
)


# -------- FastAPI Users instance + deps --------
fastapi_users = FastAPIUsers[User, uuid.UUID](
    get_user_manager,
    [auth_backend],
)

current_active_user = fastapi_users.current_user(active=True)


def require_psychologist(user: User = Depends(current_active_user)) -> User:
    if not user.is_psychologist:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only psychologists can access this endpoint",
        )
    return user


def require_superuser(
    user: User = Depends(current_active_user),
) -> User:
    if not user.is_superuser:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only superusers can access this endpoint",
        )

    return user
