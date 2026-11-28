import uuid

from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.deps import current_active_user, get_db
from app.models.user import User
from app.schemas.call import CallJoinOut, CallLeaveIn, CallPresenceIn
from app.services.call import connect_call, join_call, leave_call


router = APIRouter(
    prefix="/calls",
    tags=["Calls"],
)


@router.post(
    "/{slot_id}/join",
    response_model=CallJoinOut,
    description="Issue the RTC token. The token alone does not record attendance.",
)
async def join_call_route(
    slot_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(current_active_user),
):
    return await join_call(
        db=db,
        slot_id=slot_id,
        user=user,
    )


@router.post(
    "/{slot_id}/connected",
    status_code=status.HTTP_204_NO_CONTENT,
    description="Report a confirmed RTC connection or refresh the same connection every 10 seconds. Only an authenticated participant in a test booking can report. A closed connection returns 409 call_presence_expired.",
)
async def connect_call_route(
    slot_id: uuid.UUID,
    data: CallPresenceIn,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(current_active_user),
):
    await connect_call(db=db, slot_id=slot_id, user=user, data=data)


@router.post(
    "/{slot_id}/leave",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def leave_call_route(
    slot_id: uuid.UUID,
    data: CallLeaveIn | None = None,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(current_active_user),
):
    await leave_call(
        db=db,
        slot_id=slot_id,
        user=user,
        data=data,
    )
