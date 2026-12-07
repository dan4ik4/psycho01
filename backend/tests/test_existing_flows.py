"""Regression checks of existing account, assignment, calendar and rating features."""

import re
import secrets
from datetime import timedelta

import httpx
from app.auth.deps import get_jwt_strategy
from app.billing.models import now
from app.db.session import AsyncSessionLocal
from app.main import app
from app.models.user import User
from pwdlib.hashers.bcrypt import BcryptHasher


async def auth(user):
    return {"Authorization": "Bearer " + await get_jwt_strategy().write_token(user)}


async def test_registration_confirmation_and_real_login(monkeypatch):
    mail = []

    async def capture(**kwargs):
        mail.append(kwargs)

    monkeypatch.setattr("app.services.registration.send_email", capture)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        data = {"email": "newpatient@example.com", "password": secrets.token_urlsafe(32)}
        assert (
            await client.post("/api/v1/auth/preregister", json=data)
        ).status_code == 204
        assert len(mail) == 1
        code = re.search(r"\b\d{6}\b", mail[0]["text"])[0]
        bad_code = "111111" if code != "111111" else "222222"
        assert (
            await client.post(
                "/api/v1/auth/confirm",
                json={"email": data["email"], "otp_code": bad_code},
            )
        ).status_code == 400
        assert (
            await client.post(
                "/api/v1/auth/confirm", json={"email": data["email"], "otp_code": code}
            )
        ).status_code == 204
        login = await client.post(
            "/api/v1/auth/jwt/login",
            data={"username": data["email"], "password": data["password"]},
        )
        assert login.status_code == 200, login.text
        me = await client.get(
            "/api/v1/users/me",
            headers={"Authorization": "Bearer " + login.json()["access_token"]},
        )
        assert me.status_code == 200 and me.json()["email"] == data["email"]


async def test_login_distinguishes_email_and_password_errors(domain):
    patient, _, inactive, _, _ = domain
    password = secrets.token_urlsafe(32)
    old_hash = BcryptHasher().hash(password)
    async with AsyncSessionLocal() as db:
        registered_user = await db.get(User, patient.id)
        registered_user.hashed_password = old_hash
        inactive_user = await db.get(User, inactive.id)
        inactive_user.is_active = False
        inactive_user.hashed_password = old_hash
        await db.commit()

    endpoint = "/api/v1/auth/jwt/login"
    transport = httpx.ASGITransport(app=app, client=("127.0.0.2", 1234))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for email, supplied_password, detail in (
            ("nobody@example.com", password, "LOGIN_USER_NOT_FOUND"),
            (patient.email, "incorrect", "LOGIN_BAD_PASSWORD"),
            (inactive.email, password, "LOGIN_BAD_CREDENTIALS"),
        ):
            response = await client.post(
                endpoint, data={"username": email, "password": supplied_password}
            )
            assert response.status_code == 400
            assert response.json() == {"detail": detail}

        missing_password = await client.post(endpoint, data={"username": patient.email})
        assert missing_password.status_code == 422

        success = await client.post(
            endpoint, data={"username": f" {patient.email.upper()} ", "password": password}
        )
        assert success.status_code == 200 and success.json()["access_token"]

        invalid_credentials = {"username": patient.email, "password": "incorrect"}
        assert (await client.post(endpoint, data=invalid_credentials)).status_code == 400
        assert (await client.post(endpoint, data=invalid_credentials)).status_code == 429

    async with AsyncSessionLocal() as db:
        registered_user = await db.get(User, patient.id)
        assert registered_user.hashed_password.startswith("$argon2")


async def test_profile_cannot_elevate_privileges_and_slot_validation(domain):
    patient, psy, _, _, slot = domain
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        ph, sh = await auth(patient), await auth(psy)
        response = await client.patch(
            "/api/v1/users/me",
            headers=ph,
            json={
                "first_name": "Пациент",
                "is_superuser": True,
                "is_psychologist": True,
            },
        )
        assert (
            response.status_code == 200
            and not response.json()["is_superuser"]
            and not response.json()["is_psychologist"]
        )
        assert (await client.get("/api/v1/psychologists")).status_code == 200
        overlap = {
            "start_at": slot.start_at.isoformat(),
            "end_at": slot.end_at.isoformat(),
        }
        assert (
            await client.post("/api/v1/slots/create", headers=sh, json=overlap)
        ).status_code == 409
        assert (
            await client.post("/api/v1/slots/create", headers=ph, json=overlap)
        ).status_code == 403
        future = now() + timedelta(days=2)
        invalid = {
            "start_at": future.replace(tzinfo=None).isoformat(),
            "end_at": (future + timedelta(hours=1)).isoformat(),
        }
        assert (
            await client.post("/api/v1/slots/create", headers=sh, json=invalid)
        ).status_code == 422


async def test_assignment_request_accept_finish_and_rating_guard(domain):
    _, psy, patient, _, _ = domain
    ph, sh = await auth(patient), await auth(psy)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/v1/patient-assignments/request",
            headers=ph,
            json={
                "psychologist_id": str(psy.id),
                "comment": "Хочу начать работу с психологом",
            },
        )
        assert response.status_code == 201, response.text
        assignment_id = response.json()["id"]
        assert (
            await client.post(
                f"/api/v1/patient-assignments/{assignment_id}/accept", headers=ph
            )
        ).status_code == 403
        assert (
            await client.post(
                f"/api/v1/patient-assignments/{assignment_id}/accept", headers=sh
            )
        ).status_code == 200
        assert (
            await client.put(
                f"/api/v1/psychologists_rating/{psy.id}/rating",
                headers=ph,
                json={"rating": 5},
            )
        ).status_code == 403
        assert (
            await client.post(
                f"/api/v1/patient-assignments/{assignment_id}/finish",
                headers=ph,
                json={"comment": "Завершение локальной проверки"},
            )
        ).status_code == 200
