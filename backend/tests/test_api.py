"""HTTP contracts, authorization and end-to-end mock journeys on real PostgreSQL."""

import asyncio
import uuid
from datetime import timedelta

import httpx
import pytest
from app.ai.crud.conversation import create_ai_conversation
from app.ai.crud.message import create_ai_message
from app.ai.models.conversation import AiConversationMode
from app.ai.models.message import AiMessage, AiMessageRole
from app.auth.deps import get_jwt_strategy
from app.billing.jobs import process_operations
from app.billing.models import MoneyOperation, PricingPolicy, now
from app.db.session import AsyncSessionLocal
from app.main import app
from app.models.patient_assignment import PatientAssignment
from sqlalchemy import select


async def headers(user):
    return {"Authorization": "Bearer " + await get_jwt_strategy().write_token(user)}


async def test_ai_deadline_allows_same_message_to_be_retried(domain, monkeypatch):
    from app.ai.routes import message as message_route

    async def slow_response(**kwargs):
        await asyncio.Event().wait()

    patient_headers = await headers(domain[0])
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        chat = await client.post(
            "/api/v1/ai/conversations",
            headers=patient_headers,
            json={"mode": "self_help"},
        )
        assert chat.status_code == 201, chat.text
        path = f"/api/v1/ai/conversations/{chat.json()['id']}/messages"
        payload = {"request_id": str(uuid.uuid4()), "content": "Test message"}
        with monkeypatch.context() as patch:
            patch.setattr(message_route, "CHAT_RESPONSE_TIMEOUT_SECONDS", 0.5)
            patch.setattr("app.ai.services.message.generate_ai_reply", slow_response)
            timed_out = await client.post(path, headers=patient_headers, json=payload)
        assert timed_out.status_code == 504, timed_out.text
        summary = await client.get("/api/v1/billing/me", headers=patient_headers)
        assert summary.json()["remaining_messages"] == 3

        retried = await client.post(path, headers=patient_headers, json=payload)
        assert retried.status_code == 201, retried.text
        summary = await client.get("/api/v1/billing/me", headers=patient_headers)
        assert summary.json()["remaining_messages"] == 2


async def test_hourly_rate_quotes_price_change_and_mock_booking(domain):
    patient, psychologist, _, _, hour_slot = domain
    patient_headers, psychologist_headers = await headers(patient), await headers(psychologist)
    rate_path = "/api/v1/billing/psychologist/me"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.patch(
            rate_path, headers=psychologist_headers, json={"hourly_net_minor": 10_000}
        )
        assert response.status_code == 200, response.text
        profile = await client.get(rate_path, headers=psychologist_headers)
        assert profile.json()["hourly_net_minor"] == 10_000
        assert profile.json()["currency"] == "USD"

        start = now() + timedelta(hours=4)
        response = await client.post(
            "/api/v1/slots/create", headers=psychologist_headers,
            json={"start_at": start.isoformat(), "end_at": (start + timedelta(minutes=30)).isoformat()},
        )
        assert response.is_success, response.text
        half_slot_id = response.json()["id"]

        async def quote(slot_id):
            result = await client.get(
                f"/api/v1/billing/slots/{slot_id}/quote", headers=patient_headers
            )
            assert result.status_code == 200, result.text
            return result.json()

        hour = await quote(hour_slot.id)
        half = await quote(half_slot_id)
        assert (hour["duration_seconds"], hour["amount_minor"]) == (3600, 10_000)
        assert (half["duration_seconds"], half["amount_minor"]) == (1800, 5_000)
        assert half["test_mode"] is True

        response = await client.patch(
            rate_path, headers=psychologist_headers, json={"hourly_net_minor": 12_000}
        )
        assert response.status_code == 200, response.text
        book_path = f"/api/v1/slots/{half_slot_id}/book"
        expected = {key: half[key] for key in ("amount_minor", "currency", "test_mode")}
        payload = {"request_id": str(uuid.uuid4()), "expected_quote": expected}
        response = await client.post(book_path, headers=patient_headers, json=payload)
        assert response.status_code == 409 and response.json()["code"] == "price_changed"
        available = await client.get("/api/v1/slots/available", headers=patient_headers)
        assert half_slot_id in {item["id"] for item in available.json()}

        half = await quote(half_slot_id)
        assert half["amount_minor"] == 6_000
        expected["amount_minor"] = half["amount_minor"]
        response = await client.post(book_path, headers=patient_headers, json=payload)
        assert response.status_code == 200, response.text
        booking = response.json()
        assert booking["status"] == "pending" and booking["quote"] == half
        booked = await client.get("/api/v1/slots/booked", headers=patient_headers)
        assert booked.json() == []
        paid = await client.post(
            f"/api/v1/billing/mock/bookings/{booking['id']}/pay",
            headers=patient_headers,
            json={"outcome": "success"},
        )
        assert paid.status_code == 200 and paid.json()["status"] == "confirmed", paid.text
        booked = await client.get("/api/v1/slots/booked", headers=patient_headers)
        assert [item["id"] for item in booked.json()] == [half_slot_id]

        result = await client.post(
            f"/api/v1/slots/{half_slot_id}/cancel", headers=patient_headers, json={}
        )
        assert result.status_code == 200, result.text
        booked = await client.get("/api/v1/slots/booked", headers=patient_headers)
        assert booked.json() == []
        available = await client.get("/api/v1/slots/available", headers=patient_headers)
        assert half_slot_id in {item["id"] for item in available.json()}


async def test_patient_payment_journey_and_permissions(domain):
    patient, psy, stranger, _, slot = domain
    ph, sh, oh = await headers(patient), await headers(psy), await headers(stranger)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (await client.get("/api/v1/billing/me")).status_code == 401
        assert (await client.get("/api/v1/users/me", headers=ph)).status_code == 200
        slots = await client.get("/api/v1/slots/available", headers=ph)
        assert slots.status_code == 200 and slots.json()[0]["id"] == str(slot.id)
        assert (
            await client.patch(
                "/api/v1/billing/psychologist/me",
                headers=ph,
                json={"hourly_net_minor": 100},
            )
        ).status_code == 403
        assert (
            await client.get("/api/v1/billing/admin/operations", headers=ph)
        ).status_code == 403
        response = await client.post(
            f"/api/v1/slots/{slot.id}/book",
            headers=ph,
            json={"request_id": str(uuid.uuid4())},
        )
        assert response.status_code == 200, response.text
        booking = response.json()
        assert (
            booking["status"] == "pending"
            and booking["quote"]["amount_minor"] == 300000
        )
        path = f"/api/v1/billing/bookings/{booking['id']}"
        assert (await client.get(path, headers=oh)).status_code == 404
        assert (await client.post(path + "/checkout", headers=sh)).status_code == 403
        assert (await client.post(path + "/checkout", headers=ph)).status_code == 200
        paid = await client.post(
            f"/api/v1/billing/mock/bookings/{booking['id']}/pay",
            headers=ph,
            json={"outcome": "success"},
        )
        assert paid.status_code == 200 and paid.json()["status"] == "confirmed", (
            paid.text
        )
        assert len((await client.get("/api/v1/slots/booked", headers=ph)).json()) == 1
        assert (await client.post(path + "/cancel", headers=ph)).json()[
            "payment_status"
        ] == "refund_pending"
        await process_operations()
        assert (await client.get(path, headers=ph)).json()[
            "payment_status"
        ] == "refunded"


async def test_ai_http_quota_and_subscription(domain):
    ph = await headers(domain[0])
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", headers=ph
    ) as client:
        response = await client.post(
            "/api/v1/ai/conversations", json={"name": "API", "mode": "self_help"}
        )
        assert response.status_code == 201, response.text
        path = f"/api/v1/ai/conversations/{response.json()['id']}"
        for _ in range(3):
            sent = await client.post(
                path + "/messages",
                json={"content": "Проверка", "request_id": str(uuid.uuid4())},
            )
            assert (
                sent.status_code == 201 and sent.json()["assistant_message"]["content"]
            ), sent.text
        limited = await client.post(
            path + "/messages",
            json={"content": "Четвёртое", "request_id": str(uuid.uuid4())},
        )
        assert (
            limited.status_code == 429
            and limited.json()["code"] == "daily_limit_exceeded"
        )
        bought = await client.post(
            "/api/v1/billing/mock/subscription", json={"request_id": str(uuid.uuid4())}
        )
        assert bought.status_code == 200 and bought.json()["plan"] == "paid"
        assert (
            await client.post(
                path + "/messages",
                json={"content": "Ещё", "request_id": str(uuid.uuid4())},
            )
        ).status_code == 201
        assert (await client.delete("/api/v1/billing/mock/subscription")).json()[
            "plan"
        ] == "free"
        assert len((await client.get(path)).json()["messages"]) == 8


async def test_patient_can_delete_guided_chat_without_a_subscription(domain):
    patient, psychologist, other_patient, assignment, _ = domain
    async with AsyncSessionLocal() as db:
        chat = await create_ai_conversation(
            db,
            patient.id,
            "Old guided chat",
            AiConversationMode.GUIDED,
            assignment_id=assignment.id,
        )
        message = await create_ai_message(
            db, chat.id, AiMessageRole.USER, "Saved message"
        )
        chat_id, message_id = chat.id, message.id
        await db.commit()

    owner_headers = await headers(patient)
    conversations = "/api/v1/ai/conversations"
    path = f"{conversations}/{chat_id}"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (await client.delete(path)).status_code == 401
        assert (
            await client.delete(path, headers=await headers(psychologist))
        ).status_code == 403
        foreign = await client.delete(path, headers=await headers(other_patient))
        missing = await client.delete(
            f"{conversations}/{uuid.uuid4()}", headers=owner_headers
        )
        assert foreign.status_code == missing.status_code == 404
        assert foreign.json() == missing.json()
        assert (await client.get(path, headers=owner_headers)).status_code == 200

        results = await asyncio.gather(
            client.delete(path, headers=owner_headers),
            client.delete(path, headers=owner_headers),
        )
        deleted, repeated = sorted(results, key=lambda response: response.status_code)
        assert deleted.status_code == 204 and deleted.content == b""
        assert repeated.status_code == 404 and repeated.json() == missing.json()

        listed = await client.get(conversations, headers=owner_headers)
        assert listed.status_code == 200 and listed.json() == []
        assert (await client.get(path, headers=owner_headers)).status_code == 404
        send = await client.post(
            path + "/messages",
            headers=owner_headers,
            json={"content": "After deletion", "request_id": str(uuid.uuid4())},
        )
        assert send.status_code == 404, send.text

    async with AsyncSessionLocal() as db:
        assert await db.get(AiMessage, message_id) is None
        assert await db.get(PatientAssignment, assignment.id) is not None


async def test_full_refund_includes_all_fees_and_price_is_frozen(domain):
    patient, psy, _, _, slot = domain
    async with AsyncSessionLocal() as db:
        db.add(
            PricingPolicy(
                test_mode=True,
                tax_bps=1000,
                platform_bps=1500,
                processor_bps=300,
                processor_fixed_minor=30,
            )
        )
        await db.commit()
    ph = await headers(patient)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", headers=ph
    ) as client:
        booking = (
            await client.post(
                f"/api/v1/slots/{slot.id}/book", json={"request_id": str(uuid.uuid4())}
            )
        ).json()
        assert booking["quote"]["amount_minor"] > 300000
        await client.patch(
            "/api/v1/billing/psychologist/me",
            headers=await headers(psy),
            json={"hourly_net_minor": 600000},
        )
        paid = await client.post(
            f"/api/v1/billing/mock/bookings/{booking['id']}/pay",
            json={"outcome": "success"},
        )
        assert paid.json()["quote"] == booking["quote"]
        await client.post(f"/api/v1/billing/bookings/{booking['id']}/cancel")
    await process_operations()
    async with AsyncSessionLocal() as db:
        refund = await db.scalar(select(MoneyOperation))
        assert (
            refund.amount_minor == booking["quote"]["amount_minor"]
            and refund.status == "succeeded"
        )


async def test_admin_mock_finish_and_monthly_earnings(domain):
    patient, psy, admin, _, slot = domain
    async with AsyncSessionLocal() as db:
        db.add(admin)
        admin.is_superuser = True
        await db.commit()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        ph = await headers(patient)
        booking = (
            await client.post(
                f"/api/v1/slots/{slot.id}/book",
                headers=ph,
                json={"request_id": str(uuid.uuid4())},
            )
        ).json()
        await client.post(
            f"/api/v1/billing/mock/bookings/{booking['id']}/pay",
            headers=ph,
            json={"outcome": "success"},
        )
        finish_path = f"/api/v1/billing/mock/bookings/{booking['id']}/finish"
        assert (
            await client.post(
                finish_path,
                headers=ph,
                json={"patient_present": False, "psychologist_present": True},
            )
        ).status_code == 403
        finished = await client.post(
            finish_path,
            headers=await headers(admin),
            json={"patient_present": False, "psychologist_present": True},
        )
        assert (
            finished.status_code == 200
            and finished.json()["outcome"] == "patient_absent"
        ), finished.text
        assert (
            await client.post(
                "/api/v1/billing/mock/run-jobs", headers=await headers(admin)
            )
        ).status_code == 200
        earnings = await client.get(
            "/api/v1/billing/psychologist/earnings", headers=await headers(psy)
        )
        assert (
            earnings.status_code == 200
            and earnings.json()["totals"][0]["earned_net_minor"] == 300000
        )
        assert earnings.json()["totals"][0]["transferred_minor"] == 300000


@pytest.mark.parametrize("path", ["/docs", "/openapi.json", "/api/v1/health"])
async def test_public_routes(path):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (await client.get(path)).status_code == 200


@pytest.mark.parametrize("test_mode", [True, False])
async def test_no_demo_frontend_in_any_mode(monkeypatch, test_mode):
    from app.core.settings import settings

    for flag in ("EMAIL_TEST_MODE", "AI_TEST_MODE", "BILLING_TEST_MODE", "AGORA_TEST_MODE"):
        monkeypatch.setattr(settings, flag, test_mode)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for path in ("/", "/static/demo.html"):
            assert (await client.get(path)).status_code == 404
