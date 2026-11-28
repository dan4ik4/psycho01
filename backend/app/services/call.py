import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.billing.service import assert_call_paid
from app.core.errors import (
    CallPresenceExpiredError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
)
from app.core.settings import settings
from app.crud.call import create_call, get_call_by_slot_id
from app.crud.slot import get_latest_slot_event, get_slot_by_id
from app.models.call_presence import CallPresence
from app.models.slot import Slot
from app.models.slot_event import SlotEvent, SlotEventType
from app.models.user import User
from app.schemas.call import CallJoinOut, CallLeaveIn, CallPresenceIn
from app.services.agora import generate_agora_channel_name, generate_agora_token

PRESENCE_EXPIRY = timedelta(seconds=25)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _call_window(slot: Slot) -> tuple[datetime, datetime]:
    margin = timedelta(minutes=settings.AGORA_JOIN_WINDOW_MINUTES)
    return slot.start_at - margin, slot.end_at + margin


async def _get_booked_slot(
    db: AsyncSession, slot_id: uuid.UUID, user: User
) -> tuple[Slot, SlotEvent]:
    # Attendance, cancellation and finalization serialize on the same slot.
    slot = await get_slot_by_id(db=db, slot_id=slot_id, for_update=True)
    if slot is None:
        raise NotFoundError("Slot not found")
    booked_event = await get_latest_slot_event(db=db, slot_id=slot_id)
    if booked_event is None or booked_event.event_type != SlotEventType.BOOKED:
        raise ConflictError("Slot is not booked")
    if user.id == slot.psychologist_id:
        if not user.is_psychologist:
            raise ForbiddenError("Psychologist role is no longer active")
    elif user.id != booked_event.patient_id:
        raise ForbiddenError("You are not a participant in this call")
    counterpart_id = booked_event.patient_id if user.id == slot.psychologist_id else slot.psychologist_id
    active = await db.scalar(
        select(func.count())
        .select_from(User)
        .where(User.id.in_([user.id, counterpart_id]), User.is_active.is_(True))
    )
    if active != 2:
        raise ConflictError("A participant is unavailable")
    return slot, booked_event


def _ensure_call_open(slot: Slot, now: datetime) -> datetime:
    opens, closes = _call_window(slot)
    if now < opens:
        raise ConflictError("Call is not available yet")
    if now >= closes:
        raise ConflictError("Call is no longer available")
    return closes


async def join_call(db: AsyncSession, slot_id: uuid.UUID, user: User) -> CallJoinOut:
    slot, booked_event = await _get_booked_slot(db, slot_id, user)
    booking = await assert_call_paid(db, booked_event)
    expire_at = _ensure_call_open(slot, _now())

    call = await get_call_by_slot_id(db, slot.id)
    if call is None:
        call = await create_call(db, slot.id)
    # The slot may be rebooked after a token was issued. A token for the
    # old booking must not let its holder into the new participant's room.
    room_id = generate_agora_channel_name(str(booked_event.id))
    uid = 1 if user.id == slot.psychologist_id else 2
    token = generate_agora_token(
        channel_name=room_id, uid=uid, expire_timestamp=int(expire_at.timestamp())
    )
    result = CallJoinOut(
        call_id=call.id,
        slot_id=slot.id,
        provider=call.provider,
        room_id=room_id,
        uid=uid,
        token=token,
        app_id=settings.AGORA_APP_ID,
        presence_booking_event_id=booked_event.id
        if settings.BILLING_TEST_MODE and booking.test_mode and not booking.legacy
        else None,
    )
    await db.commit()
    return result


async def _get_test_presence(
    db: AsyncSession, slot_id: uuid.UUID, user: User, data: CallPresenceIn
) -> tuple[Slot, CallPresence | None]:
    slot, booked_event = await _get_booked_slot(db, slot_id, user)
    if data.booking_event_id != booked_event.id:
        raise ConflictError("This connection belongs to a different booking")
    if not settings.BILLING_TEST_MODE:
        raise ForbiddenError("Client attendance is only accepted for test bookings")
    booking = await assert_call_paid(db, booked_event)
    if booking.legacy or not booking.test_mode:
        raise ForbiddenError("Client attendance is only accepted for test bookings")
    if await get_call_by_slot_id(db, slot_id) is None:
        raise ConflictError("Request a call token before reporting attendance")
    presence = await db.get(
        CallPresence, (booked_event.id, user.id, data.connection_id)
    )
    return slot, presence


async def connect_call(
    db: AsyncSession, slot_id: uuid.UUID, user: User, data: CallPresenceIn
) -> None:
    slot, presence = await _get_test_presence(db, slot_id, user, data)
    now = _now()
    _ensure_call_open(slot, now)
    if presence is None:
        db.add(
            CallPresence(
                booking_event_id=data.booking_event_id,
                user_id=user.id,
                connection_id=data.connection_id,
                connected_at=now,
                last_seen_at=now,
            )
        )
    else:
        if presence.disconnected_at is not None or now - presence.last_seen_at >= PRESENCE_EXPIRY:
            raise CallPresenceExpiredError("This connection is closed. Send a new connection ID.")
        presence.last_seen_at = max(presence.last_seen_at, now)
    await db.commit()


async def leave_call(
    db: AsyncSession, slot_id: uuid.UUID, user: User, data: CallLeaveIn | None = None
) -> None:
    if data is None:
        # Older clients report a leave even when they only requested a token.
        await _get_booked_slot(db, slot_id, user)
        return
    slot, presence = await _get_test_presence(db, slot_id, user, data)
    if presence is not None and presence.disconnected_at is None:
        leave_at = min(_now(), _call_window(slot)[1])
        if data.connection_lost or leave_at - presence.last_seen_at >= PRESENCE_EXPIRY:
            leave_at = presence.last_seen_at
        presence.disconnected_at = max(presence.last_seen_at, leave_at)
    await db.commit()
