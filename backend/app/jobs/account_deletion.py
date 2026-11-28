import logging
from datetime import timedelta

from sqlalchemy import and_, delete, exists, or_, select
from starlette.concurrency import run_in_threadpool

from app.billing.models import Booking, Earning, MoneyOperation, Payment, now
from app.billing.providers.revenuecat import RevenueCatProvider
from app.billing.providers.stripe_connect import StripeConnectProvider
from app.core.mailer import send_email
from app.core.settings import settings
from app.db.session import AsyncSessionLocal
from app.models.account_deletion import (
    AccountDeletion,
    AccountDeletionChallenge,
    AccountDeletionNotice,
)
from app.models.slot import Slot
from app.models.slot_event import SlotEvent
from app.models.user import User
from app.services.account_deletion import (
    CODE_LIFETIME,
    RECEIPT_LIFETIME,
    erase_local_account,
)
from app.services.avatar import image_path

logger = logging.getLogger(__name__)


def unsettled_payment():
    return or_(
        Payment.status.in_(("refund_pending", "needs_review")),
        and_(
            Payment.status == "pending",
            Payment.provider == "stripe",
            Payment.checkout_started_at.is_not(None),
        ),
        exists().where(
            MoneyOperation.payment_id == Payment.id,
            MoneyOperation.status != "succeeded",
        ),
    )


async def erase_accounts(limit=10):
    for _ in range(limit):
        async with AsyncSessionLocal() as db:
            record = await db.scalar(
                select(AccountDeletion)
                .where(
                    AccountDeletion.completed_at.is_(None),
                    AccountDeletion.retry_at <= now(),
                )
                .order_by(AccountDeletion.retry_at, AccountDeletion.id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if not record:
                break
            receipt = record.id
            try:
                if record.user_id:
                    await erase_local_account(db, record)
                    await db.commit()
                    continue
                if record.avatar_filename:
                    path = image_path(record.avatar_filename)
                    await run_in_threadpool(path.unlink, missing_ok=True)
                    record.avatar_filename = None
                if (
                    record.revenuecat_user_id
                    and await RevenueCatProvider().remove_subscriber(
                        record.revenuecat_user_id
                    )
                ):
                    record.revenuecat_user_id = None
                if record.stripe_account_id:
                    pending = await db.scalar(
                        select(
                            exists().where(
                                Payment.destination == record.stripe_account_id,
                                unsettled_payment(),
                            )
                        )
                    )
                    if not pending:
                        await StripeConnectProvider().remove_express_account(
                            record.stripe_account_id
                        )
                        record.stripe_account_id = None
                if record.revenuecat_user_id or record.stripe_account_id:
                    record.retry_at = now() + timedelta(minutes=5)
                else:
                    record.completed_at = now()
                await db.commit()
            except Exception as error:  # noqa: BLE001 - isolated retry boundary
                await db.rollback()
                logger.warning(
                    "Account deletion requires retry (%s)", type(error).__name__
                )
                record = await db.get(AccountDeletion, receipt, with_for_update=True)
                if record and not record.completed_at:
                    record.retry_at = now() + timedelta(minutes=5)
                    await db.commit()


async def deliver_cancellation_notices(limit=20):
    for _ in range(limit):
        async with AsyncSessionLocal() as db:
            notice = await db.scalar(
                select(AccountDeletionNotice)
                .where(AccountDeletionNotice.retry_at <= now())
                .order_by(AccountDeletionNotice.retry_at, AccountDeletionNotice.id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if not notice:
                break
            user = await db.get(User, notice.user_id)
            try:
                if user and user.is_active:
                    await send_email(
                        to=user.email,
                        subject="Запись отменена в Oakle",
                        text="Одна или несколько записей отменены. Проверьте расписание в Oakle.",
                    )
                await db.delete(notice)
            except Exception as error:  # noqa: BLE001 - isolated retry boundary
                logger.warning(
                    "Cancellation notification requires retry (%s)",
                    type(error).__name__,
                )
                notice.retry_at = now() + timedelta(minutes=15)
            await db.commit()


async def purge_financial_records(db, limit=100):
    instant = now()
    cutoff = instant - timedelta(
        days=settings.ACCOUNT_DELETION_FINANCIAL_RETENTION_DAYS
    )
    unresolved = exists().where(Payment.booking_id == Booking.id, unsettled_payment())
    archived = await db.scalars(
        select(Booking)
        .where(
            or_(Booking.patient_id.is_(None), Booking.psychologist_id.is_(None)),
            Booking.status.not_in(("pending", "confirmed")),
            Booking.archived_payment_status.is_(None),
            or_(
                Booking.retention_started_at.is_(None),
                Booking.retention_started_at <= cutoff,
            ),
            ~unresolved,
        )
        .order_by(Booking.retention_started_at.asc().nulls_first(), Booking.id)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    for booking in archived:
        if booking.retention_started_at is None:
            booking.retention_started_at = instant
        if booking.retention_started_at > cutoff:
            continue
        payment = await db.scalar(
            select(Payment).where(Payment.booking_id == booking.id)
        )
        earning = await db.scalar(
            select(Earning).where(Earning.booking_id == booking.id)
        )
        if earning and earning.psychologist_id is not None and payment:
            earning.archived_transfer_minor = await db.scalar(
                select(MoneyOperation.amount_minor).where(
                    MoneyOperation.payment_id == payment.id,
                    MoneyOperation.kind == "transfer",
                    MoneyOperation.status == "succeeded",
                )
            )
        elif earning:
            await db.delete(earning)
        if payment:
            await db.execute(
                delete(MoneyOperation).where(MoneyOperation.payment_id == payment.id)
            )
            await db.delete(payment)
        booking.archived_payment_status = payment.status if payment else "legacy"
    await db.flush()

    # Keep the surviving participant's own receipt, never an empty booking record.
    booking_ids = (
        select(Booking.id)
        .where(
            Booking.patient_id.is_(None),
            Booking.psychologist_id.is_(None),
            Booking.archived_payment_status.is_not(None),
        )
        .limit(limit)
    )
    # An earning archived while its owner was active can also become detached later.
    ids = list(await db.scalars(booking_ids))
    if ids:
        await db.execute(delete(Earning).where(Earning.booking_id.in_(ids)))
        await db.execute(delete(Booking).where(Booking.id.in_(ids)))
    await db.commit()


async def clean_deletion_records(db, limit=100):
    instant = now()
    await db.execute(
        delete(AccountDeletionChallenge).where(
            AccountDeletionChallenge.sent_at <= instant - CODE_LIFETIME
        )
    )
    await db.execute(
        delete(AccountDeletion).where(
            AccountDeletion.completed_at <= instant - RECEIPT_LIFETIME
        )
    )
    # This pass uses the slot lock independently from financial cleanup.
    empty_slots = (
        select(Slot.id)
        .where(
            Slot.psychologist_id.is_(None),
            ~exists().where(
                SlotEvent.slot_id == Slot.id, SlotEvent.patient_id.is_not(None)
            ),
            ~exists().where(Booking.slot_id == Slot.id),
        )
        .order_by(Slot.id)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    await db.execute(delete(Slot).where(Slot.id.in_(empty_slots)))
    await db.commit()


async def account_deletion_job():
    await erase_accounts()
    await deliver_cancellation_notices()
    async with AsyncSessionLocal() as db:
        await purge_financial_records(db)
        await clean_deletion_records(db)
