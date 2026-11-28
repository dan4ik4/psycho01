import asyncio
import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.providers.chat import AiProviderError, AiProviderTimeout
from app.ai.schemas.message import (
    AiMessageCreate,
    AiMessageExchangeOut,
)
from app.ai.services.message import send_user_message
from app.auth.deps import current_active_user
from app.db.deps import get_db
from app.models.user import User


router = APIRouter(
    prefix="/conversations",
    tags=["AI messages"],
)

# Flutter waits 20 seconds. Bound the whole handler, including database
# waits and provider work, so the client can receive a timeout response.
CHAT_RESPONSE_TIMEOUT_SECONDS = 18


@router.post(
    "/{conversation_id}/messages",
    response_model=AiMessageExchangeOut,
    status_code=status.HTTP_201_CREATED,
    responses={504: {"description": "The AI response exceeded the time budget. Retry with the same request_id."}},
)
async def send_ai_message_endpoint(
    conversation_id: uuid.UUID,
    data: AiMessageCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(current_active_user),
) -> AiMessageExchangeOut:
    try:
        async with asyncio.timeout(CHAT_RESPONSE_TIMEOUT_SECONDS):
            return await send_user_message(
                db=db,
                conversation_id=conversation_id,
                user=user,
                request_id=data.request_id,
                content=data.content,
            )

    except (TimeoutError, AiProviderTimeout) as error:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="AI response timed out",
        ) from error
    except AiProviderError as error:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(error),
        ) from error
