"""Keep only webhook fields consumed by billing reconciliation."""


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
