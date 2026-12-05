"""Store provider events with only the fields needed for reconciliation."""

import uuid

from sqlalchemy.dialects.postgresql import insert

from app.billing.errors import BillingError
from app.billing.models import ProviderEvent, now


def billing_event_payload(provider: str, payload: dict) -> dict:
    if provider == "stripe":
        event_type = payload.get("type")
        obj = payload.get("data", {}).get("object", {})
        if event_type == "payment_intent.succeeded":
            obj = {
                **{
                    key: obj[key]
                    for key in ("id", "amount_received", "currency", "latest_charge")
                    if key in obj
                },
                "metadata": {"payment_id": obj.get("metadata", {}).get("payment_id")},
            }
        elif event_type == "account.updated":
            obj = {
                key: obj[key]
                for key in ("id", "charges_enabled", "payouts_enabled")
                if key in obj
            }
        else:
            obj = {}
        return {"type": event_type, "data": {"object": obj}}

    event = payload.get("event", {})
    keys = (
        "app_user_id",
        "original_app_user_id",
        "aliases",
        "transferred_from",
        "transferred_to",
    )
    return {"event": {key: event[key] for key in keys if key in event}}


async def save_provider_event(db, provider, external_id, payload):
    if not isinstance(external_id, str) or not external_id or len(external_id) > 200:
        raise BillingError("invalid_event", "Invalid event ID", status_code=400)
    await db.execute(
        insert(ProviderEvent)
        .values(
            id=uuid.uuid4(),
            provider=provider,
            external_id=external_id,
            payload=billing_event_payload(provider, payload),
            status="pending",
            created_at=now(),
        )
        .on_conflict_do_nothing(
            index_elements=[ProviderEvent.provider, ProviderEvent.external_id]
        )
    )
    await db.commit()
