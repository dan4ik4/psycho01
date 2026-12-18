from sqlalchemy import delete, func

from app.db.session import AsyncSessionLocal
from app.models.auth_session import AuthSession


async def cleanup_expired_sessions():
    async with AsyncSessionLocal() as db:
        await db.execute(
            delete(AuthSession).where(AuthSession.expires_at <= func.now())
        )
        await db.commit()
