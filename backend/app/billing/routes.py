import hmac
import uuid
from typing import Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.deps import current_active_user, require_psychologist, require_superuser
from app.billing.access import access_summary, lock_account
from app.billing.earnings import psychologist_earnings
from app.billing.errors import BillingError
from app.billing.events import save_provider_event
from app.billing.models import (
    Booking,
    MoneyOperation,
    Payment,
    PricingPolicy,
    ProviderEvent,
    PsychologistBilling,
    Subscription,
    now,
)
from app.billing.pricing import psychologist_rate, quote_slot_by_id, set_psychologist_rate
from app.billing.providers.stripe_connect import (
    StripeConnectProvider,
    verify_stripe_event,
)
from app.billing.service import (
    booking_view,
    checkout,
    confirm_payment,
    lock_booking,
    owned_booking,
)
from app.billing.subscription import mock_purchase, sync_subscription
from app.core.errors import ConflictError, ForbiddenError, NotFoundError
from app.core.settings import settings
from app.db.deps import get_db
from app.models.user import User

router = APIRouter(prefix="/billing", tags=["Billing"])


class MockAttendance(BaseModel):
    patient_present: bool
    psychologist_present: bool


@router.post("/mock/bookings/{booking_id}/finish")
async def simulate_finish(
    booking_id: uuid.UUID,
    data: MockAttendance,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_superuser),
):
    mock_only()
    slot, booking, payment = await lock_booking(db, booking_id)
    if not booking.test_mode or booking.legacy:
        raise ForbiddenError("Only mock bookings can be simulated")
    if booking.status in ("completed", "missed"):
        return await booking_view(db, booking)
    if booking.status != "confirmed":
        raise ConflictError("Pay the booking before simulating the result")
    from app.billing.service import finalize_finances
    from app.crud.slot import create_slot_event
    from app.models.slot_event import SlotEventType

    await finalize_finances(
        db,
        slot.id,
        booking.booked_event_id,
        data.patient_present,
        data.psychologist_present,
    )
    await create_slot_event(
        db,
        slot.id,
        SlotEventType.COMPLETED
        if data.patient_present and data.psychologist_present
        else SlotEventType.MISSED,
        performed_by_id=user.id,
        patient_id=booking.patient_id,
        comment="BILLING_TEST_MODE: simulated attendance result",
    )
    await db.commit()
    return await booking_view(db, booking)


class RequestKey(BaseModel):
    request_id: uuid.UUID


class RateIn(BaseModel):
    hourly_net_minor: int = Field(
        gt=0,
        le=100_000_000,
        description="Net hourly rate in USD cents. Example: 10000 = $100 net/hour; client total includes fees.",
    )


class RateOut(BaseModel):
    hourly_net_minor: int | None = Field(
        description="Net hourly rate in cents; null means the psychologist must set a rate."
    )
    currency: str = Field(description="ISO 4217 currency; new rates use USD.")
    test_mode: bool
    connected: bool


class QuoteRates(BaseModel):
    tax_bps: int
    platform_bps: int
    processor_bps: int
    processor_fixed_minor: int


class SlotQuoteOut(BaseModel):
    hourly_net_minor: int
    duration_seconds: int
    net_minor: int
    amount_minor: int = Field(description="Final client total in minor currency units, including fees")
    currency: str
    tax_minor: int
    platform_fee_minor: int
    processor_fee_estimate_minor: int
    rounding_minor: int
    rates: QuoteRates
    rate_basis: Literal["gross"]
    test_mode: bool
    policy_id: str


class OnboardingOut(BaseModel):
    test_mode: bool
    connected: bool
    url: str | None


class MockResult(BaseModel):
    outcome: Literal["success", "failure"] = "success"


class PolicyIn(BaseModel):
    tax_bps: int = Field(ge=0, lt=10000)
    platform_bps: int = Field(ge=0, lt=10000)
    processor_bps: int = Field(ge=0, lt=10000)
    processor_fixed_minor: int = Field(ge=0, le=100_000_000)

    @model_validator(mode="after")
    def total(self):
        if self.tax_bps + self.platform_bps + self.processor_bps >= 10000:
            raise ValueError("Combined rates must be less than 100%")
        return self


def mock_only():
    if not settings.BILLING_TEST_MODE:
        raise NotFoundError("Not found")


@router.get("/me")
async def me(
    db: AsyncSession = Depends(get_db), user: User = Depends(current_active_user)
):
    return await access_summary(db, user.id)


@router.post("/subscription/sync")
async def sync(
    db: AsyncSession = Depends(get_db), user: User = Depends(current_active_user)
):
    return await sync_subscription(db, user.id)


@router.post("/mock/subscription")
async def buy_mock(
    data: RequestKey,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(current_active_user),
    _: None = Depends(mock_only),
):
    if user.is_psychologist:
        raise ForbiddenError("Only patients can buy AI access")
    return await mock_purchase(db, user.id, data.request_id)


@router.delete("/mock/subscription")
async def expire_mock(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(current_active_user),
    _: None = Depends(mock_only),
):
    await lock_account(db, user.id)
    sub = await db.scalar(
        select(Subscription).where(
            Subscription.user_id == user.id, Subscription.test_mode.is_(True)
        )
    )
    if sub:
        sub.expires_at = now()
    await db.commit()
    return await access_summary(db, user.id)


@router.get("/psychologist/me", response_model=RateOut)
async def profile(
    db: AsyncSession = Depends(get_db), user: User = Depends(require_psychologist)
):
    return await psychologist_rate(db, user.id)


@router.patch(
    "/psychologist/me",
    response_model=RateOut,
    description="Psychologist only. Set a net hourly rate in USD cents. Onboarding is not required to save the rate.",
)
async def set_rate(
    data: RateIn,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_psychologist),
):
    return await set_psychologist_rate(db, user.id, data.hourly_net_minor)


@router.post(
    "/psychologist/onboarding",
    response_model=OnboardingOut,
    description="No body. Not required to save a rate. Test mode returns connected=true. Live mode: set a rate first, then follow the returned Stripe onboarding URL.",
)
async def onboarding(
    db: AsyncSession = Depends(get_db), user: User = Depends(require_psychologist)
):
    if settings.BILLING_TEST_MODE:
        return {"test_mode": True, "connected": True, "url": None}
    await lock_account(db, user.id)
    result = await db.get(PsychologistBilling, user.id)
    if not result or result.hourly_net_minor is None:
        raise ConflictError("Set your hourly rate first")
    provider = StripeConnectProvider()
    if not result.stripe_account_id:
        if not settings.STRIPE_CONNECT_COUNTRY:
            raise BillingError("country_required", "Connect country must be configured")
        account = await provider.request(
            "POST",
            "accounts",
            key=f"psychologist:{user.id}",
            data={
                "type": "express",
                "country": settings.STRIPE_CONNECT_COUNTRY,
                "capabilities[transfers][requested]": "true",
                "capabilities[card_payments][requested]": "true",
                "metadata[user_id]": str(user.id),
            },
        )
        result.stripe_account_id = account["id"]
        await db.commit()
    account = await provider.account(result.stripe_account_id)
    result.charges_enabled, result.payouts_enabled = (
        account.get("charges_enabled", False),
        account.get("payouts_enabled", False),
    )
    await db.commit()
    link = await provider.request(
        "POST",
        "account_links",
        data={
            "account": result.stripe_account_id,
            "type": "account_onboarding",
            "return_url": settings.FRONTEND_URL + "/billing/onboarding",
            "refresh_url": settings.FRONTEND_URL + "/billing/onboarding",
        },
    )
    return {
        "test_mode": False,
        "url": link["url"],
        "connected": result.charges_enabled and result.payouts_enabled,
    }


@router.post("/admin/pricing-policy")
async def policy(
    data: PolicyIn,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_superuser),
):
    record = PricingPolicy(
        **data.model_dump(),
        test_mode=settings.BILLING_TEST_MODE,
        created_by_id=user.id,
        currency=settings.BILLING_CURRENCY,
    )
    db.add(record)
    await db.commit()
    return {
        "id": record.id,
        "test_mode": settings.BILLING_TEST_MODE,
        **data.model_dump(),
    }


@router.get("/slots/{slot_id}/quote", response_model=SlotQuoteOut)
async def quote(
    slot_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(current_active_user),
):
    return await quote_slot_by_id(db, slot_id)


@router.get("/bookings")
async def bookings(
    db: AsyncSession = Depends(get_db), user: User = Depends(current_active_user)
):
    records = (
        await db.scalars(
            select(Booking)
            .where(
                Booking.test_mode == settings.BILLING_TEST_MODE,
                (Booking.patient_id == user.id) | (Booking.psychologist_id == user.id),
            )
            .order_by(Booking.created_at.desc())
            .limit(100)
        )
    ).all()
    return [await booking_view(db, b) for b in records]


@router.get("/bookings/{booking_id}")
async def get_booking(
    booking_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(current_active_user),
):
    return await booking_view(db, await owned_booking(db, booking_id, user))


@router.post("/bookings/{booking_id}/checkout")
async def begin_checkout(
    booking_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(current_active_user),
):
    return await checkout(db, booking_id, user)


@router.post("/bookings/{booking_id}/cancel")
async def cancel(
    booking_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(current_active_user),
):
    initial = await owned_booking(db, booking_id, user)
    if initial.patient_id != user.id:
        raise ForbiddenError("Use slot cancellation with a comment as the psychologist")
    slot, booking, payment = await lock_booking(db, booking_id)
    if booking.status == "pending":
        booking.status = "cancelled"
        await db.commit()
    elif booking.status == "confirmed":
        from app.services.slot import cancel_slot_booking

        await cancel_slot_booking(db, slot.id, user)
    elif booking.status != "cancelled":
        raise ConflictError("Booking cannot be cancelled")
    return await booking_view(db, booking)


@router.post("/mock/bookings/{booking_id}/pay")
async def mock_pay(
    booking_id: uuid.UUID,
    data: MockResult,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(current_active_user),
    _: None = Depends(mock_only),
):
    initial = await owned_booking(db, booking_id, user)
    if initial.patient_id != user.id or not initial.test_mode:
        raise ForbiddenError("Only the booking patient can simulate payment")
    slot, booking, payment = await lock_booking(db, booking_id)
    if not payment:
        raise ConflictError("Legacy booking does not have a payment")
    if data.outcome == "failure":
        if payment.status != "pending":
            raise ConflictError("Payment already resolved")
        payment.status = "failed"
        booking.status = "cancelled"
    else:
        booking = await confirm_payment(
            db,
            payment.id,
            external_id=f"mock_payment_{payment.id}",
            amount_minor=payment.amount_minor,
            currency=payment.currency,
        )
    await db.commit()
    return await booking_view(db, booking)


@router.get("/psychologist/earnings")
async def earnings(
    year: int = 0,
    month: int = 0,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_psychologist),
):
    return await psychologist_earnings(db, user.id, year, month)


@router.get("/admin/operations")
async def operations(
    db: AsyncSession = Depends(get_db), user: User = Depends(require_superuser)
):
    records = (
        await db.scalars(
            select(MoneyOperation)
            .join(Payment)
            .join(Booking)
            .where(Booking.test_mode == settings.BILLING_TEST_MODE)
            .order_by(MoneyOperation.created_at.desc())
            .limit(100)
        )
    ).all()
    return [
        dict(
            id=o.id,
            payment_id=o.payment_id,
            kind=o.kind,
            amount_minor=o.amount_minor,
            status=o.status,
            attempts=o.attempts,
            last_error=o.last_error,
        )
        for o in records
    ]


@router.get("/admin/payments")
async def payment_audit(
    db: AsyncSession = Depends(get_db), user: User = Depends(require_superuser)
):
    rows = (
        await db.execute(
            select(Payment, Booking)
            .join(Booking)
            .where(Booking.test_mode == settings.BILLING_TEST_MODE)
            .order_by(Payment.created_at.desc())
            .limit(100)
        )
    ).all()
    return [
        dict(
            id=p.id,
            booking_id=b.id,
            status=p.status,
            amount_minor=p.amount_minor,
            currency=p.currency,
            actual_fee_minor=p.actual_fee_minor,
            actual_fee_currency=p.actual_fee_currency,
            external_id=p.external_id,
            checkout_id=p.checkout_id,
            outcome=b.outcome,
        )
        for p, b in rows
    ]


@router.get("/admin/events")
async def event_audit(
    db: AsyncSession = Depends(get_db), user: User = Depends(require_superuser)
):
    if settings.BILLING_TEST_MODE:
        return []
    rows = (
        await db.scalars(
            select(ProviderEvent).order_by(ProviderEvent.created_at.desc()).limit(100)
        )
    ).all()
    return [
        dict(
            id=e.id,
            provider=e.provider,
            external_id=e.external_id,
            status=e.status,
            last_error=e.last_error,
        )
        for e in rows
    ]


@router.post("/mock/run-jobs")
async def run_jobs(
    user: User = Depends(require_superuser), _: None = Depends(mock_only)
):
    from app.billing.jobs import billing_job
    from app.db.session import AsyncSessionLocal
    from app.services.lesson_finalization_service import resolve_expired_lesson_outcomes

    async with AsyncSessionLocal() as db:
        finalized = await resolve_expired_lesson_outcomes(db)
    await billing_job()
    return {"finalized": finalized}


@router.post("/webhooks/stripe")
async def stripe_webhook(request: Request, db: AsyncSession = Depends(get_db)):
    if settings.BILLING_TEST_MODE:
        raise NotFoundError("Not found")
    body = await request.body()
    if len(body) > 1_000_000:
        raise BillingError("invalid_event", "Event too large", status_code=413)
    event = verify_stripe_event(body, request.headers.get("stripe-signature", ""))
    if not event.get("livemode"):
        return {"ignored": "sandbox"}
    await save_provider_event(db, "stripe", event.get("id"), event)
    return {"received": True}


@router.post("/webhooks/revenuecat")
async def revenuecat_webhook(request: Request, db: AsyncSession = Depends(get_db)):
    if settings.BILLING_TEST_MODE:
        raise NotFoundError("Not found")
    if not settings.REVENUECAT_WEBHOOK_TOKEN or not hmac.compare_digest(
        request.headers.get("authorization", ""), settings.REVENUECAT_WEBHOOK_TOKEN
    ):
        raise ForbiddenError("Invalid webhook authorization")
    body = await request.body()
    if len(body) > 1_000_000:
        raise BillingError("invalid_event", "Event too large", status_code=413)
    try:
        import json

        payload = json.loads(body)
        event = payload["event"]
        if event.get("environment") == "SANDBOX":
            return {"ignored": "sandbox"}
        await save_provider_event(db, "revenuecat", event.get("id"), payload)
    except (ValueError, KeyError, TypeError, AttributeError):
        raise BillingError("invalid_event", "Invalid event body", status_code=400)
    return {"received": True}
