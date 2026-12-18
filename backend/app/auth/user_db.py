from uuid import UUID

from fastapi_users import exceptions
from fastapi_users_db_sqlalchemy import SQLAlchemyUserDatabase
from sqlalchemy import select

from app.models.user import User
from app.services.auth_session import revoke_all_sessions


class UserDatabase(SQLAlchemyUserDatabase[User, UUID]):
    async def lock_credentials(self, user: User) -> bool:
        """Check that the password verified before taking the lock is still current."""
        digest = await self.session.scalar(
            select(User.hashed_password)
            .where(User.id == user.id, User.is_active.is_(True))
            .with_for_update()
        )
        return digest == user.hashed_password

    async def update(self, user: User, update_dict: dict) -> User:
        if "hashed_password" in update_dict:
            if not await self.lock_credentials(user):
                raise exceptions.InvalidResetPasswordToken()
            await revoke_all_sessions(self.session, user)
        # fastapi-users commits here, including the revocation above.
        return await super().update(user, update_dict)
