"""Summarize a psychologist's earnings for the requested billing month."""

from datetime import datetime
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.billing.errors import BillingError
from app.billing.models import Earning, MoneyOperation, Payment, now
from app.core.settings import settings


async def psychologist_earnings(
    db: AsyncSession, psychologist_id: UUID, year: int, month: int
) -> dict:
    local = now().astimezone(ZoneInfo(settings.BILLING_TIMEZONE))
    year, month = year or local.year, month or local.month
    try:
        start = datetime(year, month, 1, tzinfo=local.tzinfo)
        end = (
            datetime(year + 1, 1, 1, tzinfo=local.tzinfo)
            if month == 12
            else datetime(year, month + 1, 1, tzinfo=local.tzinfo)
        )
    except ValueError:
        raise BillingError("invalid_period", "Invalid year/month", status_code=400)
    rows = (
        await db.execute(
            select(
                Earning.currency, func.sum(Earning.net_minor), func.count(Earning.id)
            )
            .where(
                Earning.psychologist_id == psychologist_id,
                Earning.test_mode == settings.BILLING_TEST_MODE,
                Earning.created_at >= start,
                Earning.created_at < end,
            )
            .group_by(Earning.currency)
        )
    ).all()
    transferred = dict(
        (
            await db.execute(
                select(
                    Earning.currency,
                    func.sum(
                        func.coalesce(
                            Earning.archived_transfer_minor,
                            MoneyOperation.amount_minor,
                            0,
                        )
                    ),
                )
                .outerjoin(Payment, Payment.booking_id == Earning.booking_id)
                .outerjoin(
                    MoneyOperation,
                    (MoneyOperation.payment_id == Payment.id)
                    & (MoneyOperation.kind == "transfer")
                    & (MoneyOperation.status == "succeeded"),
                )
                .where(
                    Earning.psychologist_id == psychologist_id,
                    Earning.test_mode == settings.BILLING_TEST_MODE,
                    Earning.created_at >= start,
                    Earning.created_at < end,
                )
                .group_by(Earning.currency)
            )
        ).all()
    )
    return {
        "year": year,
        "month": month,
        "timezone": settings.BILLING_TIMEZONE,
        "test_mode": settings.BILLING_TEST_MODE,
        "totals": [
            dict(
                currency=c,
                earned_net_minor=int(n),
                sessions=count,
                transferred_minor=int(transferred.get(c, 0)),
            )
            for c, n, count in rows
        ],
        "bank_payouts": "Managed by the connected account; a transfer is not a bank payout",
    }
