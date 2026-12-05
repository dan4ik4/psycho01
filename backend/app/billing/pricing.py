from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.billing.errors import BillingError
from app.billing.models import PricingPolicy, PsychologistBilling
from app.core.errors import NotFoundError
from app.core.settings import settings
from app.crud.slot import get_slot_by_id
from app.models.user import User


def calculate_quote(hourly_net_minor, seconds, currency, rates):
    if hourly_net_minor <= 0 or seconds <= 0:
        raise BillingError("invalid_price", "Rate and duration must be positive")
    tax, platform, processor, fixed = rates
    if min(rates) < 0 or tax + platform + processor >= 10000:
        raise BillingError(
            "invalid_pricing_policy", "Total percentage must be below 100%"
        )
    net = int(
        (Decimal(hourly_net_minor) * Decimal(str(seconds)) / 3600).quantize(
            Decimal(1), rounding=ROUND_HALF_UP
        )
    )
    if net < 1:
        raise BillingError(
            "invalid_price", "Session price must be at least one minor currency unit"
        )
    gross = int(
        (
            Decimal(net + fixed) * 10000 / (10000 - tax - platform - processor)
        ).to_integral_value(rounding=ROUND_CEILING)
    )

    def portion(bps):
        return int(
            (Decimal(gross) * bps / 10000).quantize(Decimal(1), rounding=ROUND_HALF_UP)
        )

    # Rounding is explicit; never reduce the promised net amount.
    while gross - portion(tax) - portion(platform) - portion(processor) - fixed < net:
        gross += 1
    return dict(
        hourly_net_minor=hourly_net_minor,
        duration_seconds=int(seconds),
        net_minor=net,
        amount_minor=gross,
        currency=currency,
        tax_minor=portion(tax),
        platform_fee_minor=portion(platform),
        processor_fee_estimate_minor=portion(processor) + fixed,
        rounding_minor=gross
        - net
        - portion(tax)
        - portion(platform)
        - portion(processor)
        - fixed,
        rates=dict(
            tax_bps=tax,
            platform_bps=platform,
            processor_bps=processor,
            processor_fixed_minor=fixed,
        ),
        rate_basis="gross",
        test_mode=settings.BILLING_TEST_MODE,
    )


async def pricing_rates(db, currency):
    policy = await db.scalar(
        select(PricingPolicy)
        .where(
            PricingPolicy.test_mode == settings.BILLING_TEST_MODE,
            PricingPolicy.currency == currency,
        )
        .order_by(PricingPolicy.created_at.desc(), PricingPolicy.id.desc())
        .limit(1)
    )
    if policy:
        rates = (
            policy.tax_bps,
            policy.platform_bps,
            policy.processor_bps,
            policy.processor_fixed_minor,
        )
    elif settings.BILLING_TEST_MODE:
        rates = (0, 0, 0, 0)
    else:
        rates = (
            settings.BILLING_TAX_BPS,
            settings.BILLING_PLATFORM_FEE_BPS,
            settings.BILLING_PROCESSOR_FEE_BPS,
            settings.BILLING_PROCESSOR_FIXED_MINOR,
        )
        if any(x is None for x in rates):
            raise BillingError(
                "pricing_not_configured",
                "Live tax and fee settings must be explicitly configured",
                status_code=503,
            )
    return rates, str(policy.id) if policy else (
        "mock-zero-rates" if settings.BILLING_TEST_MODE else "server-settings"
    )


async def quote_slot(db, slot):
    profile = await db.get(PsychologistBilling, slot.psychologist_id)
    if not profile or profile.hourly_net_minor is None:
        raise BillingError("rate_not_set", "Psychologist must set an hourly rate")
    rates, policy_id = await pricing_rates(db, profile.currency)
    quote = calculate_quote(
        profile.hourly_net_minor,
        (slot.end_at - slot.start_at).total_seconds(),
        profile.currency,
        rates,
    )
    quote["policy_id"] = policy_id
    return quote


async def quote_slot_by_id(db: AsyncSession, slot_id: UUID) -> dict:
    slot = await get_slot_by_id(db, slot_id)
    if not slot or slot.psychologist_id is None:
        raise NotFoundError("Slot not found")
    psychologist = await db.get(User, slot.psychologist_id)
    if not psychologist or not psychologist.is_active:
        raise NotFoundError("Slot not found")
    return await quote_slot(db, slot)


async def psychologist_rate(db: AsyncSession, user_id: UUID) -> dict:
    result = await db.get(PsychologistBilling, user_id)
    return dict(
        hourly_net_minor=result.hourly_net_minor if result else None,
        currency=result.currency if result else settings.BILLING_CURRENCY,
        test_mode=settings.BILLING_TEST_MODE,
        connected=settings.BILLING_TEST_MODE
        or bool(result and result.charges_enabled and result.payouts_enabled),
    )


async def set_psychologist_rate(
    db: AsyncSession, user_id: UUID, hourly_net_minor: int
) -> dict:
    await db.execute(
        insert(PsychologistBilling)
        .values(
            user_id=user_id,
            hourly_net_minor=hourly_net_minor,
            currency=settings.BILLING_CURRENCY,
            charges_enabled=False,
            payouts_enabled=False,
        )
        .on_conflict_do_update(
            index_elements=[PsychologistBilling.user_id],
            set_={
                "hourly_net_minor": hourly_net_minor,
                "currency": settings.BILLING_CURRENCY,
            },
        )
    )
    await db.commit()
    return await psychologist_rate(db, user_id)
