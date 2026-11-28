import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request, Response, status
from fastapi.responses import HTMLResponse
from fastapi_users.manager import BaseUserManager
from pydantic import EmailStr
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.deps import current_active_user, get_user_manager
from app.core.errors import NotFoundError, ValidationError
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
    issue_email_code,
    policy_for_user,
    receipt_status,
    request_by_email_code,
    request_by_password,
)

router = APIRouter(tags=["Account deletion"])
web = APIRouter(include_in_schema=False)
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


def _page(message: str = "", *, status_code: int = 200) -> HTMLResponse:
    days = settings.ACCOUNT_DELETION_FINANCIAL_RETENTION_DAYS
    return HTMLResponse(
        f"""<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Удаление аккаунта Oakle</title></head>
<body><main>
<h1>Удаление аккаунта Oakle</h1>
<p>Подтвердите почту, чтобы удалить аккаунт без установки приложения.</p>
<p>Профиль, фото, личные чаты и связанные рекомендации будут удалены.
Будущие сеансы будут отменены. В истории второго участника останутся сведения о сеансе
с подписью «Удалённый аккаунт».</p>
<p>Oakle хранит платёжные документы до завершения расчётов и ещё {days} дн.
после этого. Срок хранения данных у платёжных провайдеров может отличаться.</p>
<p>Чтобы остановить продление подписки, откройте
<a href="https://apps.apple.com/account/subscriptions">подписки App Store</a> или
<a href="https://play.google.com/store/account/subscriptions">подписки Google Play</a>.</p>
{message}
<h2>Получить код</h2>
<form action="/delete-account/code" method="post">
<label>Почта аккаунта <input name="email" type="email" autocomplete="email" maxlength="254" required></label>
<button type="submit">Отправить код</button>
</form>
<h2>Подтвердить удаление</h2>
<form action="/delete-account/confirm" method="post">
<label>Почта аккаунта <input name="email" type="email" autocomplete="email" maxlength="254" required></label>
<label>Код из письма <input name="code" autocomplete="one-time-code" minlength="32" maxlength="32" required></label>
<button type="submit">Удалить аккаунт</button>
</form>
<h2>Проверить статус</h2>
<form action="/delete-account/status" method="post">
<label>Номер запроса <input name="receipt" minlength="36" maxlength="36" required></label>
<button type="submit">Проверить</button>
</form></main></body></html>""",
        status_code=status_code,
        headers={
            **NO_CACHE,
            "Content-Security-Policy": "default-src 'none'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
            "Referrer-Policy": "no-referrer",
        },
    )


@web.get("/delete-account", response_class=HTMLResponse)
async def deletion_page():
    return _page()


@web.post("/delete-account/code", response_class=HTMLResponse)
@limiter.limit("5/minute")
async def send_deletion_code(
    request: Request,
    email: Annotated[EmailStr, Form()],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    await issue_email_code(db, email)
    return _page(
        '<p role="status">Если аккаунт активен и почта подтверждена, отправим код. '
        "Он действует 15 минут.</p>",
        status_code=202,
    )


@web.post("/delete-account/confirm", response_class=HTMLResponse)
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
        return _page('<p role="alert">Код неверный или просрочен.</p>', status_code=400)
    return _page(
        f'<p role="status">Запрос принят. Сохраните номер запроса <strong>{result.receipt}</strong>, '
        "чтобы проверить завершение удаления.</p>",
        status_code=202,
    )


@web.post("/delete-account/status", response_class=HTMLResponse)
@limiter.limit("30/minute")
async def web_deletion_status(
    request: Request,
    receipt: Annotated[uuid.UUID, Form()],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    try:
        result = await receipt_status(db, receipt)
    except NotFoundError:
        return _page(
            '<p role="alert">Запрос не найден или его номер истёк.</p>', status_code=404
        )
    if result.status == "completed":
        return _page('<p role="status">Аккаунт удалён.</p>')
    return _page('<p role="status">Запрос принят. Очистка ещё выполняется.</p>')
