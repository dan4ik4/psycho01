"""Exercise both deletion paths against PostgreSQL and the mock payment provider."""

import uuid
from datetime import timedelta

import httpx
from fastapi_users.password import PasswordHelper
from sqlalchemy import func, select
from test_api import headers
from test_billing import booked, end_session

from app.ai.models.conversation import AiConversation
from app.billing.jobs import process_operations
from app.billing.models import (
    Booking,
    Earning,
    MoneyOperation,
    Payment,
    Subscription,
    now,
)
from app.billing.subscription import mock_purchase
from app.core.settings import settings
from app.db.session import AsyncSessionLocal
from app.jobs.account_deletion import (
    account_deletion_job,
    erase_accounts,
    purge_financial_records,
)
from app.main import app
from app.models.account_deletion import AccountDeletion, AccountDeletionChallenge
from app.models.patient_assignment import PatientAssignment
from app.models.psychologist_rating import PsychologistRating
from app.models.user import User

REQUEST = "/api/v1/users/me/deletion-requests"
PASSWORD = "oakle-deletion-test-password"


async def set_password(user):
    async with AsyncSessionLocal() as db:
        locked = await db.get(User, user.id)
        locked.hashed_password = PasswordHelper().hash(PASSWORD)
        await db.commit()


def web_client(address):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=(address, 9876)),
        base_url="http://test",
    )


async def test_patient_deletion_refunds_future_booking_and_detaches_history(
    domain, monkeypatch
):
    patient, psychologist, stranger, assignment, slot = domain
    monkeypatch.setattr(settings, "ACCOUNT_DELETION_FINANCIAL_RETENTION_DAYS", 30)
    booking_id, payment_id = await booked(domain)
    await set_password(patient)
    async with AsyncSessionLocal() as db:
        saved_psychologist = await db.get(User, psychologist.id)
        saved_psychologist.average_rating = 5
        saved_psychologist.ratings_count = 1
        db.add_all(
            [
                AiConversation(patient_id=patient.id),
                AiConversation(patient_id=stranger.id),
                PsychologistRating(
                    patient_id=patient.id, psychologist_id=psychologist.id, rating=5
                ),
            ]
        )
        await db.commit()
        await mock_purchase(db, patient.id, uuid.uuid4())

    async with web_client("127.0.0.11") as client:
        patient_headers = await headers(patient)
        policy = await client.get(
            "/api/v1/users/me/deletion-policy", headers=patient_headers
        )
        assert policy.json() == {
            "financial_retention_days": 30,
            "upcoming_bookings": 1,
            "store_subscription_renews": False,
        }
        wrong = await client.post(
            REQUEST, headers=patient_headers, json={"password": "wrong"}
        )
        assert wrong.status_code == 403
        assert (
            await client.get("/api/v1/users/me", headers=patient_headers)
        ).status_code == 200
        accepted = await client.post(
            REQUEST, headers=patient_headers, json={"password": PASSWORD}
        )
        assert accepted.status_code == 202, accepted.text
        assert accepted.json()["status"] == "pending"
        receipt = {"receipt": accepted.json()["receipt"]}
        assert (
            await client.get("/api/v1/users/me", headers=patient_headers)
        ).status_code in (401, 403)
        assert (await client.post(REQUEST + "/status", json=receipt)).json()[
            "status"
        ] == "pending"

        await account_deletion_job()
        assert (await client.post(REQUEST + "/status", json=receipt)).json()[
            "status"
        ] == "completed"
        result = await client.get(
            "/api/v1/slots/history", headers=await headers(psychologist)
        )
        assert result.status_code == 200, result.text
        (entry,) = result.json()
        assert entry["id"] == str(slot.id)
        assert entry["patient_account_deleted"] and entry["patient"] is None
        assert entry["status"] == "cancelled"
        assert entry["latest_event"]["patient_id"] is None
        assert (
            await client.get("/api/v1/slots/history", headers=await headers(stranger))
        ).json() == []

    async with AsyncSessionLocal() as db:
        assert await db.get(User, patient.id) is None
        assert await db.get(PatientAssignment, assignment.id) is None
        assert not (await db.get(User, psychologist.id)).ratings_count
        assert await db.scalar(select(func.count()).select_from(Subscription)) == 0
        assert (await db.scalar(select(AiConversation))).patient_id == stranger.id
        assert (await db.get(Booking, booking_id)).patient_id is None
        assert (await db.get(Payment, payment_id)).status == "refund_pending"
        # Even a zero-day policy cannot remove a refund still waiting for settlement.
        monkeypatch.setattr(settings, "ACCOUNT_DELETION_FINANCIAL_RETENTION_DAYS", 0)
        await purge_financial_records(db)
        assert await db.get(Payment, payment_id, populate_existing=True) is not None

    await process_operations()
    monkeypatch.setattr(settings, "ACCOUNT_DELETION_FINANCIAL_RETENTION_DAYS", 30)
    async with AsyncSessionLocal() as db:
        await purge_financial_records(db)
        booking = await db.get(Booking, booking_id)
        assert booking.retention_started_at is not None
        assert (await db.get(Payment, payment_id)).status == "refunded"
        booking.retention_started_at = now() - timedelta(days=31)
        await db.commit()

    async with AsyncSessionLocal() as db:
        await purge_financial_records(db)
        assert await db.get(Payment, payment_id) is None
        assert await db.scalar(select(MoneyOperation)) is None
        assert (await db.get(Booking, booking_id)).archived_payment_status == "refunded"


async def test_psychologist_deletes_via_public_email_page(
    domain, monkeypatch, tmp_path
):
    patient, psychologist, _, assignment, _ = domain
    booking_id, _ = await booked(domain)
    filename = "a" * 32 + ".webp"
    avatar = tmp_path / filename
    avatar.write_bytes(b"mock file")
    monkeypatch.setattr(settings, "AVATAR_STORAGE_DIR", str(tmp_path))
    async with AsyncSessionLocal() as db:
        user = await db.get(User, psychologist.id)
        user.avatar_filename = filename
        db.add_all(
            [
                AiConversation(patient_id=patient.id, assignment_id=assignment.id),
                AiConversation(patient_id=patient.id),
            ]
        )
        await db.commit()

    mail = []

    async def fake_email(**message):
        mail.append(message)

    monkeypatch.setattr("app.services.account_deletion.send_email", fake_email)
    async with web_client("127.0.0.12") as client:
        assert (await client.get("/delete-account")).status_code == 200
        missing = await client.post(
            "/delete-account/code", data={"email": "unknown@example.com"}
        )
        sent = await client.post(
            "/delete-account/code", data={"email": psychologist.email}
        )
        assert missing.text == sent.text and sent.status_code == 202
        await client.post("/delete-account/code", data={"email": psychologist.email})
        assert len(mail) == 1
        code = mail[0]["text"].split(": ", 1)[1].splitlines()[0]
        async with AsyncSessionLocal() as db:
            challenge = await db.get(AccountDeletionChallenge, psychologist.id)
            assert challenge.code_hash != code
            challenge.sent_at = now() - timedelta(minutes=16)
            await db.commit()
        expired = await client.post(
            "/delete-account/confirm", data={"email": psychologist.email, "code": code}
        )
        assert expired.status_code == 400
        await client.post("/delete-account/code", data={"email": psychologist.email})
        code = mail[-1]["text"].split(": ", 1)[1].splitlines()[0]
        form = {"email": psychologist.email, "code": code}
        confirmed = await client.post("/delete-account/confirm", data=form)
        assert confirmed.status_code == 202
        assert (
            await client.post("/delete-account/confirm", data=form)
        ).status_code == 400
        assert (await client.get("/api/v1/psychologists")).json() == []
        assert (
            await client.get(f"/api/v1/psychologists/photos/{filename}")
        ).status_code == 404

        await account_deletion_job()
        assert not avatar.exists()
        async with AsyncSessionLocal() as db:
            deletion = await db.scalar(select(AccountDeletion))
            assert deletion.completed_at is not None
            booking = await db.get(Booking, booking_id)
            assert booking.psychologist_id is None and booking.assignment_id is None
            assert (await db.scalar(select(AiConversation))).assignment_id is None

        page = await client.post(
            "/delete-account/status", data={"receipt": str(deletion.id)}
        )
        assert "Аккаунт удалён" in page.text and page.status_code == 200
        history = await client.get(
            "/api/v1/slots/history", headers=await headers(patient)
        )
        (entry,) = history.json()
        assert (
            entry["psychologist_account_deleted"] and entry["psychologist_id"] is None
        )
        assert entry["status"] == "cancelled"


async def test_completed_session_and_transferred_total_survive_purge(domain):
    patient, psychologist, _, _, _ = domain
    booking_id, payment_id = await booked(domain)
    await end_session(booking_id, True, True)
    await set_password(patient)

    async with web_client("127.0.0.13") as client:
        result = await client.post(
            REQUEST, headers=await headers(patient), json={"password": PASSWORD}
        )
        assert result.status_code == 202, result.text
        # The normal finalizer has not yet processed the ended session.
        await erase_accounts()
        await process_operations()
        async with AsyncSessionLocal() as db:
            await purge_financial_records(db)
            assert await db.get(Payment, payment_id) is None
            earning = await db.scalar(
                select(Earning).where(Earning.booking_id == booking_id)
            )
            assert earning.archived_transfer_minor == earning.net_minor
        history = await client.get(
            "/api/v1/slots/history", headers=await headers(psychologist)
        )
        (entry,) = history.json()
        assert entry["status"] == "completed" and entry["patient_account_deleted"]
        result = await client.get(
            "/api/v1/billing/psychologist/earnings", headers=await headers(psychologist)
        )
        (item,) = result.json()["totals"]
        assert (
            item["transferred_minor"] == item["earned_net_minor"] == earning.net_minor
        )


async def test_unknown_receipt_has_no_account_information():
    async with web_client("127.0.0.14") as client:
        response = await client.post(
            REQUEST + "/status", json={"receipt": str(uuid.uuid4())}
        )
        assert response.status_code == 404
        assert response.json() == {"detail": "Deletion receipt not found"}


async def test_provider_cleanup_retries_while_refund_is_pending(domain, monkeypatch):
    from app.billing.models import PsychologistBilling

    _, psychologist, _, _, _ = domain
    async with AsyncSessionLocal() as db:
        bill = await db.get(PsychologistBilling, psychologist.id)
        bill.stripe_account_id = "acct_deletion_test"
        db.add(
            Subscription(
                user_id=psychologist.id, provider="revenuecat", test_mode=False
            )
        )
        await db.commit()
    await booked(domain)
    await set_password(psychologist)
    checks = []

    async def remove_subscriber(_, user_id):
        checks.append(("revenuecat", user_id))
        return checks.count(("revenuecat", user_id)) > 1

    async def remove_express_account(_, account_id):
        checks.append(("stripe", account_id))

    monkeypatch.setattr(
        "app.jobs.account_deletion.RevenueCatProvider.remove_subscriber",
        remove_subscriber,
    )
    monkeypatch.setattr(
        "app.jobs.account_deletion.StripeConnectProvider.remove_express_account",
        remove_express_account,
    )
    async with web_client("127.0.0.15") as client:
        response = await client.post(
            REQUEST, headers=await headers(psychologist), json={"password": PASSWORD}
        )
        assert response.status_code == 202
        receipt = {"receipt": response.json()["receipt"]}
        await erase_accounts()
        assert checks == [("revenuecat", psychologist.id)]
        assert (await client.post(REQUEST + "/status", json=receipt)).json()[
            "status"
        ] == "pending"

        await process_operations()
        async with AsyncSessionLocal() as db:
            deletion = await db.scalar(select(AccountDeletion))
            deletion.retry_at = now() - timedelta(seconds=1)
            await db.commit()
        await erase_accounts()
        assert checks[-2:] == [
            ("revenuecat", psychologist.id),
            ("stripe", "acct_deletion_test"),
        ]
        assert (await client.post(REQUEST + "/status", json=receipt)).json()[
            "status"
        ] == "completed"
