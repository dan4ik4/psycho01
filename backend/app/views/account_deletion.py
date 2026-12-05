"""Render the account deletion page and its notices."""

import uuid
from html import escape
from pathlib import Path
from string import Template

from fastapi.responses import HTMLResponse

from app.core.settings import settings

TEMPLATE = Template(Path(__file__).with_suffix(".html").read_text(encoding="utf-8"))


def render_deletion_page(
    notice: str = "", *, receipt: uuid.UUID | None = None, status_code: int = 200
) -> HTMLResponse:
    notice_html = ""
    if receipt is not None:
        notice_html = (
            '<p role="status">Запрос принят. Сохраните номер запроса '
            f"<strong>{receipt}</strong>, чтобы проверить завершение удаления.</p>"
        )
    elif notice:
        role = "alert" if status_code >= 400 else "status"
        notice_html = f'<p role="{role}">{escape(notice)}</p>'

    return HTMLResponse(
        TEMPLATE.substitute(
            days=settings.ACCOUNT_DELETION_FINANCIAL_RETENTION_DAYS,
            notice=notice_html,
        ),
        status_code=status_code,
        headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": "default-src 'none'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
            "Referrer-Policy": "no-referrer",
        },
    )
