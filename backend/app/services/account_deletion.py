import logging
import secrets
import uuid
from datetime import timedelta

from sqlalchemy import delete, exists, func, or_, select, update
from starlette.concurrency import run_in_threadpool

from app.billing.access import lock_account
from app.billing.models import Booking, Payment, PsychologistBilling, Subscription, now
from app.billing.service import cancel_finances
from app.core.email import normalize_email
from app.core.errors import ForbiddenError, NotFoundError, ValidationError
from app.core.mailer import send_email
from app.core.otp import hash_code, verify_code
from app.core.settings import settings
from app.crud.psychologist_rating import recalculate_psychologist_rating_cache
from app.crud.slot import create_slot_event, get_latest_slot_event
from app.crud.user import get_user_by_id
from app.models.account_deletion import (
    AccountDeletion,
    AccountDeletionChallenge,
    AccountDeletionNotice,
)
from app.models.call import Call
from app.models.call_presence import CallPresence
from app.models.patient_assignment import PatientAssignment
from app.models.pending_registration import PendingRegistration
from app.models.psychologist_rating import PsychologistRating
from app.models.slot import Slot
from app.models.slot_event import SlotEvent, SlotEventType
from app.models.user import User
from app.schemas.account_deletion import AccountDeletionPolicy, AccountDeletionStatus
from app.services.auth_session import revoke_all_sessions
from app.services.lesson_finalization_service import finalize_booked_session

logger = logging.getLogger(__name__)
CODE_LIFETIME = timedelta(minutes=15)
RECEIPT_LIFETIME = timedelta(days=30)


def deletion_status(record: AccountDeletion) -> AccountDeletionStatus:
    return AccountDeletionStatus(
        receipt=record.id,
        status="completed" if record.completed_at else "pending",
        requested_at=record.requested_at,
        completed_at=record.completed_at,
    )


async def receipt_status(db, receipt: uuid.UUID) -> AccountDeletionStatus:
    record = await db.get(AccountDeletion, receipt)
    if not record or (
        record.completed_at and record.completed_at <= now() - RECEIPT_LIFETIME
    ):
        raise NotFoundError("Deletion receipt not found")
    return deletion_status(record)


async def policy_for_user(db, user: User) -> AccountDeletionPolicy:
    upcoming_bookings = await db.scalar(
        select(func.count())
        .select_from(Booking)
        .join(Slot)
        .where(
            or_(Booking.patient_id == user.id, Booking.psychologist_id == user.id),
            Booking.status == "confirmed",
            Slot.end_at > now(),
        )
    )
    renews = await db.scalar(
        select(
            exists().where(
                Subscription.user_id == user.id,
                Subscription.test_mode.is_(False),
                Subscription.will_renew.is_(True),
            )
        )
    )
    return AccountDeletionPolicy(
        financial_retention_days=settings.ACCOUNT_DELETION_FINANCIAL_RETENTION_DAYS,
        upcoming_bookings=upcoming_bookings or 0,
        store_subscription_renews=bool(renews),
    )


async def _active_user_by_email(db, email: str) -> User | None:
    return await db.scalar(
        select(User)
        .where(
            func.lower(User.email) == normalize_email(email), User.is_active.is_(True)
        )
        .execution_options(populate_existing=True)
        .with_for_update()
    )


async def issue_email_code(db, email: str) -> None:
    user = await _active_user_by_email(db, email)
    if not user or not user.is_verified:
        return
    instant = now()
    challenge = await db.get(AccountDeletionChallenge, user.id)
    if challenge and challenge.sent_at > instant - timedelta(minutes=1):
        return
    code = secrets.token_hex(16)
    digest = hash_code(code, settings.REG_CODE_SECRET)
    if challenge:
        challenge.code_hash, challenge.sent_at = digest, instant
    else:
        db.add(
            AccountDeletionChallenge(user_id=user.id, code_hash=digest, sent_at=instant)
        )
    await db.commit()
    try:
        await send_email(
            to=user.email,
            subject="Подтверждение удаления аккаунта Oakle",
            text=(
                f"Код для страницы удаления аккаунта Oakle: {code}\n\n"
                "Он действует 15 минут. Вводите его только если хотите удалить аккаунт. "
                "Если вы этого не запрашивали, проигнорируйте письмо."
            ),
        )
    except Exception as error:  # noqa: BLE001 - avoid disclosing whether the email exists
        # Keep the response generic for existing and unknown addresses.
        logger.warning(
            "Deletion verification delivery failed (%s)", type(error).__name__
        )


async def request_by_email_code(db, email: str, code: str) -> AccountDeletionStatus:
    user = await _active_user_by_email(db, email)
    challenge = await db.get(AccountDeletionChallenge, user.id) if user else None
    if (
        not user
        or not user.is_verified
        or not challenge
        or challenge.sent_at <= now() - CODE_LIFETIME
        or not verify_code(code.strip(), challenge.code_hash, settings.REG_CODE_SECRET)
    ):
        raise ValidationError("Invalid or expired confirmation code")
    return await _accept_deletion(db, user)


async def request_by_password(db, user_id, password, password_helper):
    # Do the verification before locking a row, then verify it has not changed.
    requester = await db.get(User, user_id)
    if not requester or not requester.is_active:
        raise NotFoundError("Active account not found")
    digest = requester.hashed_password
    valid, _ = await run_in_threadpool(
        password_helper.verify_and_update, password, digest
    )
    if not valid:
        raise ForbiddenError("Incorrect password")
    user = await get_user_by_id(db, user_id, for_update=True)
    if not user or not user.is_active:
        raise NotFoundError("Active account not found")
    if user.hashed_password != digest:
        raise ForbiddenError("Password changed. Confirm with your current password")
    return await _accept_deletion(db, user)


async def _accept_deletion(db, user: User) -> AccountDeletionStatus:
    instant = now()
    record = AccountDeletion(
        user_id=user.id,
        requested_at=instant,
        retry_at=instant,
        avatar_filename=user.avatar_filename,
    )
    user.is_active = False
    await revoke_all_sessions(db, user)
    await db.execute(
        delete(AccountDeletionChallenge).where(
            AccountDeletionChallenge.user_id == user.id
        )
    )
    db.add(record)
    await db.commit()
    return deletion_status(record)


async def _affected_slots(db, user_id):
    bookings = exists().where(
        Booking.slot_id == Slot.id,
        or_(Booking.patient_id == user_id, Booking.psychologist_id == user_id),
    )
    events = exists().where(
        SlotEvent.slot_id == Slot.id,
        or_(SlotEvent.patient_id == user_id, SlotEvent.performed_by_id == user_id),
    )
    return (
        await db.scalars(
            select(Slot)
            .where(or_(Slot.psychologist_id == user_id, bookings, events))
            .order_by(Slot.id)
            .with_for_update()
        )
    ).all()


async def _finalize_ended_test_session(db, slot, event, instant):
    if slot.end_at > instant or not settings.BILLING_TEST_MODE:
        return False
    booking = await db.scalar(
        select(Booking).where(
            Booking.booked_event_id == event.id,
            Booking.status == "confirmed",
            Booking.test_mode.is_(True),
            Booking.legacy.is_(False),
        )
    )
    if not booking:
        return False
    presence = (
        await db.scalars(
            select(CallPresence)
            .where(CallPresence.booking_event_id == event.id)
            .order_by(CallPresence.connected_at)
        )
    ).all()
    await finalize_booked_session(
        db,
        slot,
        event,
        [interval for interval in presence if interval.user_id == event.patient_id],
        [interval for interval in presence if interval.user_id == slot.psychologist_id],
    )
    await db.flush()
    return True


async def _cancel_and_detach_sessions(db, slots, user_id):
    notified = set()
    for slot in slots:
        owns_slot = slot.psychologist_id == user_id
        latest = await get_latest_slot_event(db, slot.id)
        active_booked = (
            latest is not None
            and latest.event_type == SlotEventType.BOOKED
            and (owns_slot or latest.patient_id == user_id)
        )
        if active_booked:
            instant = now()
            if not await _finalize_ended_test_session(db, slot, latest, instant):
                await cancel_finances(db, slot.id)
                await create_slot_event(
                    db, slot.id, SlotEventType.CANCELLED, patient_id=latest.patient_id
                )
                counterpart = latest.patient_id if owns_slot else slot.psychologist_id
                if counterpart and slot.end_at > instant:
                    notified.add(counterpart)
        elif owns_slot or await db.scalar(
            select(
                exists().where(
                    Booking.slot_id == slot.id,
                    Booking.patient_id == user_id,
                    Booking.status == "pending",
                )
            )
        ):
            await cancel_finances(db, slot.id)

        # Strip free text in the detached relationship, even where written by the
        # counterpart, because it may identify the deleted account.
        event_scope = SlotEvent.slot_id == slot.id
        if not owns_slot:
            event_scope = event_scope & or_(
                SlotEvent.patient_id == user_id, SlotEvent.performed_by_id == user_id
            )
        await db.execute(update(SlotEvent).where(event_scope).values(comment=None))

    await db.execute(
        update(SlotEvent)
        .where(SlotEvent.patient_id == user_id)
        .values(patient_account_deleted=True)
    )
    if notified:
        active_recipients = await db.scalars(
            select(User.id).where(User.id.in_(notified), User.is_active.is_(True))
        )
        db.add_all(
            AccountDeletionNotice(user_id=recipient, retry_at=now())
            for recipient in active_recipients
        )

    # Empty schedule entries from the deleted psychologist have no history to show.
    keep_slot = exists().where(Booking.slot_id == Slot.id) | exists().where(
        SlotEvent.slot_id == Slot.id, SlotEvent.patient_id.is_not(None)
    )
    await db.execute(delete(Slot).where(Slot.psychologist_id == user_id, ~keep_slot))
    await db.execute(
        delete(Call).where(
            Call.slot_id.in_(select(Slot.id).where(Slot.psychologist_id == user_id))
        )
    )


async def erase_local_account(db, record: AccountDeletion) -> None:
    user_id = record.user_id
    await lock_account(db, user_id)
    # Keep the normal financial lock order: assignment, slot, booking, payment.
    await db.execute(
        select(PatientAssignment.id)
        .where(
            or_(
                PatientAssignment.patient_id == user_id,
                PatientAssignment.psychologist_id == user_id,
            )
        )
        .order_by(PatientAssignment.id)
        .with_for_update()
    )
    slots = await _affected_slots(db, user_id)
    await _cancel_and_detach_sessions(db, slots, user_id)
    affected_bookings = select(Booking.id).where(
        or_(Booking.patient_id == user_id, Booking.psychologist_id == user_id)
    )
    await db.execute(
        update(Payment)
        .where(Payment.booking_id.in_(affected_bookings))
        .values(checkout_url=None)
    )

    rated_ids = (
        await db.scalars(
            select(PsychologistRating.psychologist_id).where(
                PsychologistRating.patient_id == user_id
            )
        )
    ).all()
    user = await get_user_by_id(db, user_id, for_update=True)
    if not user:
        return
    await db.execute(
        delete(PendingRegistration).where(
            func.lower(PendingRegistration.email) == normalize_email(user.email)
        )
    )
    real_subscription = await db.scalar(
        select(
            exists().where(
                Subscription.user_id == user_id,
                Subscription.test_mode.is_(False),
            )
        )
    )
    if (
        real_subscription
        or settings.BILLING_LIVE_ENABLED
        and not settings.BILLING_TEST_MODE
    ):
        record.revenuecat_user_id = user_id
    billing_profile = await db.get(PsychologistBilling, user_id)
    if billing_profile:
        record.stripe_account_id = billing_profile.stripe_account_id
    # CASCADE removes user-owned data, ratings, connected
    # billing profiles, assignments, care plans, AI messages and call presence.
    await db.delete(user)
    await db.flush()

    for psychologist_id in sorted(rated_ids):
        psychologist = await get_user_by_id(db, psychologist_id, for_update=True)
        if psychologist:
            await recalculate_psychologist_rating_cache(db, psychologist=psychologist)

    record.user_id = None
