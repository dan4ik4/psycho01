import uuid
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.billing.models import Booking
from app.billing.service import finalize_finances
from app.core.settings import settings
from app.crud.slot import get_latest_slot_event
from app.models.call_presence import CallPresence
from app.models.slot import Slot
from app.models.slot_event import SlotEvent, SlotEventType


def _have_common_presence(
    patient: list[CallPresence], psychologist: list[CallPresence]
) -> bool:
    # Each list is ordered by connection time. An unclosed interval ends
    # at its last confirmed report, not at the end of the slot.
    i = j = 0
    while i < len(patient) and j < len(psychologist):
        p, s = patient[i], psychologist[j]
        p_end = p.disconnected_at or p.last_seen_at
        s_end = s.disconnected_at or s.last_seen_at
        if max(p.connected_at, s.connected_at) < min(p_end, s_end):
            return True
        if p_end <= s_end:
            i += 1
        else:
            j += 1
    return False


async def finalize_booked_session(db, slot, booked_event, patient_presence, psychologist_presence):
    patient_joined = bool(patient_presence)
    psychologist_joined = bool(psychologist_presence)
    attended_together = _have_common_presence(patient_presence, psychologist_presence)
    await finalize_finances(
        db, slot.id, booked_event.id, patient_joined, psychologist_joined,
        attended_together=attended_together,
    )

    event_type = SlotEventType.COMPLETED if attended_together else SlotEventType.MISSED
    if attended_together:
        comment = "Both participants were present together"
    elif patient_joined and psychologist_joined:
        comment = "The participants were never present together"
    elif psychologist_joined:
        comment = "The patient did not join the call"
    elif patient_joined:
        comment = "The psychologist did not join the call"
    else:
        comment = "Neither participant joined the call"
    db.add(SlotEvent(
        slot_id=slot.id,
        patient_id=booked_event.patient_id,
        event_type=event_type,
        comment=comment,
    ))


async def resolve_expired_lesson_outcomes(
    db: AsyncSession, limit: int = 100
) -> int:
    # Reports are accepted from the app only for test bookings.
    # Real settlement requires provider-side RTC evidence.
    if not settings.BILLING_TEST_MODE:
        return 0

    cutoff = datetime.now(timezone.utc) - timedelta(
        minutes=settings.AGORA_JOIN_WINDOW_MINUTES,
    )
    ranked = (
        select(
            SlotEvent.id.label("event_id"),
            SlotEvent.slot_id.label("slot_id"),
            func.row_number()
            .over(
                partition_by=SlotEvent.slot_id,
                order_by=(SlotEvent.created_at.desc(), SlotEvent.id.desc()),
            )
            .label("position"),
        )
        .subquery()
    )
    result = await db.execute(
        select(Slot, SlotEvent)
        .join(ranked, and_(ranked.c.slot_id == Slot.id, ranked.c.position == 1))
        .join(SlotEvent, SlotEvent.id == ranked.c.event_id)
        .join(Booking, Booking.booked_event_id == SlotEvent.id)
        .where(
            Slot.end_at <= cutoff,
            SlotEvent.event_type == SlotEventType.BOOKED,
            Booking.status == "confirmed",
            Booking.test_mode.is_(True),
            Booking.legacy.is_(False),
        )
        .order_by(Slot.end_at, Slot.id)
        .limit(limit)
        .with_for_update(of=Slot, skip_locked=True)
    )
    rows = result.all()
    if not rows:
        return 0

    presence_rows = await db.scalars(
        select(CallPresence)
        .where(CallPresence.booking_event_id.in_([event.id for _, event in rows]))
        .order_by(CallPresence.connected_at)
    )
    presence: dict[tuple[uuid.UUID, uuid.UUID], list[CallPresence]] = defaultdict(list)
    for interval in presence_rows:
        presence[interval.booking_event_id, interval.user_id].append(interval)

    finalized = 0
    for slot, booked_event in rows:
        current = await get_latest_slot_event(db, slot.id)
        if current is None or current.id != booked_event.id or booked_event.patient_id is None:
            continue
        patient_id = booked_event.patient_id
        patient_presence = presence.get((booked_event.id, patient_id), [])
        psychologist_presence = presence.get((booked_event.id, slot.psychologist_id), [])
        await finalize_booked_session(db, slot, booked_event, patient_presence, psychologist_presence)
        finalized += 1

    await db.commit()
    return finalized
