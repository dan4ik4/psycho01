import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request, status
from fastapi.responses import HTMLResponse
from pydantic import EmailStr
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import NotFoundError, ValidationError
from app.core.rate_limiter import limiter
from app.db.deps import get_db
from app.services.account_deletion import (
    issue_email_code,
    receipt_status,
    request_by_email_code,
)
from app.views.account_deletion import render_deletion_page

router = APIRouter(include_in_schema=False)


@router.get("/delete-account", response_class=HTMLResponse)
async def deletion_page():
    return render_deletion_page()


@router.post("/delete-account/code", response_class=HTMLResponse)
@limiter.limit("5/minute")
async def send_deletion_code(
    request: Request,
    email: Annotated[EmailStr, Form()],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    await issue_email_code(db, email)
    return render_deletion_page(
        "Если аккаунт активен и почта подтверждена, отправим код. Он действует 15 минут.",
        status_code=status.HTTP_202_ACCEPTED,
    )


@router.post("/delete-account/confirm", response_class=HTMLResponse)
@limiter.limit("10/minute")
async def confirm_web_deletion(
    request: Request,
    email: Annotated[EmailStr, Form()],
    code: Annotated[str, Form(min_length=32, max_length=32)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    try:
        result = await request_by_email_code(db, email, code)
    except ValidationError:
        return render_deletion_page(
            "Код неверный или просрочен.", status_code=status.HTTP_400_BAD_REQUEST
        )
    return render_deletion_page(
        receipt=result.receipt, status_code=status.HTTP_202_ACCEPTED
    )


@router.post("/delete-account/status", response_class=HTMLResponse)
@limiter.limit("30/minute")
async def web_deletion_status(
    request: Request,
    receipt: Annotated[uuid.UUID, Form()],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    try:
        result = await receipt_status(db, receipt)
    except NotFoundError:
        return render_deletion_page(
            "Запрос не найден или его номер истёк.",
            status_code=status.HTTP_404_NOT_FOUND,
        )
    if result.status == "completed":
        return render_deletion_page("Аккаунт удалён.")
    return render_deletion_page("Запрос принят. Очистка ещё выполняется.")
