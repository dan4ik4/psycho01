from datetime import UTC, datetime, timedelta
from uuid import UUID

import jwt
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import InvalidRefreshToken
from app.core.settings import settings
from app.models.auth_session import AuthSession
from app.models.user import User
from app.schemas.auth import TokenPair

ACCESS_AUDIENCE = "fastapi-users:auth"
REFRESH_AUDIENCE = "oakle:refresh"
RETRY_WINDOW = timedelta(seconds=60)


def _now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def _decode(token: str, audience: str) -> dict:
    return jwt.decode(
        token,
        settings.JWT_SECRET,
        algorithms=["HS256"],
        audience=audience,
        options={"require": ["sub", "exp", "aud"]},
    )


def _pair(session: AuthSession, now: datetime) -> TokenPair:
    # Derive the same pair on a retry without storing either credential.
    issued = session.rotated_at or now
    access_exp = min(
        issued + timedelta(seconds=settings.AUTH_ACCESS_TTL_SECONDS), session.expires_at
    )
    claims = {
        "sub": str(session.user_id),
        "sid": str(session.id),
        "generation": session.generation,
        "iat": issued,
    }

    def sign(audience: str, expires: datetime) -> str:
        return jwt.encode(
            {**claims, "aud": [audience], "exp": expires},
            settings.JWT_SECRET,
            algorithm="HS256",
        )

    return TokenPair(
        access_token=sign(ACCESS_AUDIENCE, access_exp),
        expires_in=int((access_exp - now).total_seconds()),
        refresh_token=sign(REFRESH_AUDIENCE, session.expires_at),
        refresh_expires_in=int((session.expires_at - now).total_seconds()),
    )


async def start_session(db: AsyncSession, user: User) -> TokenPair:
    now = _now()
    session = AuthSession(
        user_id=user.id,
        expires_at=now + timedelta(days=settings.AUTH_REFRESH_TTL_DAYS),
    )
    db.add(session)
    await db.flush()
    pair = _pair(session, now)
    await db.commit()
    return pair


async def resolve_access(
    db: AsyncSession, token: str | None
) -> tuple[User, UUID | None] | None:
    if not token:
        return None
    try:
        claims = _decode(token, ACCESS_AUDIENCE)
        user_id = UUID(claims["sub"])
        sid = UUID(claims["sid"]) if "sid" in claims else None
    except (jwt.PyJWTError, ValueError, TypeError, AttributeError):
        return None

    query = select(User).where(User.id == user_id)
    if sid is None:
        query = query.where(User.legacy_tokens_revoked.is_(False))
    else:
        query = query.join(AuthSession).where(
            AuthSession.id == sid, AuthSession.expires_at > func.now()
        )
    user = await db.scalar(query)
    return (user, sid) if user is not None else None


async def rotate_session(
    db: AsyncSession, refresh_token: str, request_id: UUID | None
) -> TokenPair:
    try:
        claims = _decode(refresh_token, REFRESH_AUDIENCE)
        user_id = UUID(claims["sub"])
        sid = UUID(claims["sid"])
        generation = claims["generation"]
    except (jwt.PyJWTError, ValueError, TypeError, AttributeError, KeyError):
        raise InvalidRefreshToken() from None

    # Serialize rotations across workers. A second request must see the new generation.
    session = await db.scalar(
        select(AuthSession)
        .join(User)
        .where(
            AuthSession.id == sid,
            AuthSession.user_id == user_id,
            User.is_active.is_(True),
        )
        .with_for_update(of=AuthSession)
    )
    now = _now()
    if session is None or session.expires_at <= now:
        raise InvalidRefreshToken()

    if generation == session.generation:
        session.generation += 1
        session.rotated_at = now
        session.last_request_id = request_id
        session.expires_at = now + timedelta(days=settings.AUTH_REFRESH_TTL_DAYS)
    elif not (
        request_id is not None
        and request_id == session.last_request_id
        and generation == session.generation - 1
        and session.rotated_at is not None
        and now - session.rotated_at < RETRY_WINDOW
    ):
        # A consumed token was reused outside the lost-response retry case.
        await db.delete(session)
        await db.commit()
        raise InvalidRefreshToken()

    pair = _pair(session, now)
    await db.commit()
    return pair


async def end_session(db: AsyncSession, user: User, sid: UUID | None) -> None:
    if sid is not None:
        await db.execute(
            delete(AuthSession).where(
                AuthSession.user_id == user.id, AuthSession.id == sid
            )
        )
    else:
        user.legacy_tokens_revoked = True
    await db.commit()


async def revoke_all_sessions(db: AsyncSession, user: User) -> None:
    """Run inside the same transaction as the password change or deactivation."""
    user.legacy_tokens_revoked = True
    await db.execute(delete(AuthSession).where(AuthSession.user_id == user.id))
