import asyncio
from datetime import timedelta
from itertools import count
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import pytest_asyncio
from fastapi_users.password import PasswordHelper
from sqlalchemy import select, update

from app.auth.deps import get_jwt_strategy
from app.auth.user_db import UserDatabase
from app.core.settings import settings
from app.db.session import AsyncSessionLocal
from app.jobs.auth_sessions import cleanup_expired_sessions
from app.main import app
from app.models.auth_session import AuthSession
from app.models.user import User
from app.services import auth_session

JWT = "/api/v1/auth/jwt"
ME = "/api/v1/users/me"
PASSWORD = "local-test-password"
addresses = count(10)


@pytest_asyncio.fixture
async def client(domain):
    async with AsyncSessionLocal() as db:
        user = await db.get(User, domain[0].id)
        user.hashed_password = PasswordHelper().hash(PASSWORD)
        await db.commit()
    transport = httpx.ASGITransport(
        app=app, client=(f"127.0.1.{next(addresses)}", 1000)
    )
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


async def login(client, user, password=PASSWORD):
    response = await client.post(
        JWT + "/login", data={"username": user.email, "password": password}
    )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    pair = response.json()
    assert pair["token_type"] == "bearer"
    assert pair["expires_in"] == settings.AUTH_ACCESS_TTL_SECONDS
    assert pair["refresh_expires_in"] == settings.AUTH_REFRESH_TTL_DAYS * 86400
    return pair


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


async def refresh(client, token, request_id=None, expected=200):
    data = {"refresh_token": token}
    if request_id is not None:
        data["request_id"] = request_id
    response = await client.post(JWT + "/refresh", json=data)
    assert response.status_code == expected
    if expected == 401:
        assert response.json() == {"detail": "INVALID_REFRESH_TOKEN"}
    else:
        assert response.headers["cache-control"] == "no-store"
    return response.json()


async def check_access(client, token, status):
    assert (await client.get(ME, headers=bearer(token))).status_code == status


async def check_revoked(client, pair):
    await check_access(client, pair["access_token"], 401)
    await refresh(client, pair["refresh_token"], expected=401)


async def test_refresh_after_access_expiry_and_token_separation(
    client, domain, monkeypatch
):
    old_time = auth_session._now() - timedelta(days=2)
    with monkeypatch.context() as patch:
        patch.setattr(auth_session, "_now", lambda: old_time)
        first = await login(client, domain[0])
    await check_access(client, first["access_token"], 401)
    await check_access(client, first["refresh_token"], 401)
    second = await refresh(client, first["refresh_token"])
    assert second["refresh_token"] != first["refresh_token"]
    assert second["refresh_expires_in"] == 30 * 86400
    await check_access(client, second["access_token"], 200)
    for bad in (second["access_token"], "broken", second["refresh_token"] + "xx"):
        await refresh(client, bad, expected=401)
    assert (await client.post(JWT + "/refresh", json={})).status_code == 422
    await refresh(client, second["refresh_token"])


async def test_concurrent_retry_and_replay_on_one_device(client, domain):
    first = await login(client, domain[0])
    other = await login(client, domain[0])
    request_id = str(uuid4())
    rotations = await asyncio.gather(
        *(refresh(client, first["refresh_token"], request_id) for _ in range(3))
    )
    for key in ("refresh_token", "access_token"):
        assert len({r[key] for r in rotations}) == 1
        assert rotations[0][key] != first[key]
    await check_access(client, rotations[0]["access_token"], 200)
    await refresh(client, first["refresh_token"], str(uuid4()), expected=401)
    await check_revoked(client, rotations[0])
    await check_access(client, other["access_token"], 200)
    await refresh(client, other["refresh_token"])


async def test_retry_window_and_no_implicit_retry(client, domain, monkeypatch):
    first = await login(client, domain[0])
    request_id = str(uuid4())
    rotated = await refresh(client, first["refresh_token"], request_id)
    later = auth_session._now() + timedelta(seconds=60)
    with monkeypatch.context() as patch:
        patch.setattr(auth_session, "_now", lambda: later)
        await refresh(client, first["refresh_token"], request_id, expected=401)
    await check_revoked(client, rotated)
    other = await login(client, domain[0])
    next_pair = await refresh(client, other["refresh_token"])
    await refresh(client, other["refresh_token"], expected=401)
    await check_revoked(client, next_pair)


async def test_logout_revokes_only_current_session(client, domain):
    legacy = await get_jwt_strategy().write_token(domain[0])
    first = await login(client, domain[0])
    second = await login(client, domain[0])
    rotated = await refresh(client, first["refresh_token"])
    assert (await client.post(JWT + "/logout")).status_code == 401
    for token in (rotated["access_token"], legacy):
        response = await client.post(JWT + "/logout", headers=bearer(token))
        assert response.status_code == 204 and not response.content
        await check_access(client, token, 401)
    await check_revoked(client, first)
    await check_revoked(client, rotated)
    await check_access(client, second["access_token"], 200)
    await refresh(client, second["refresh_token"])


async def test_password_reset_revokes_all_devices(client, domain, monkeypatch):
    sent = []

    async def capture(**kwargs):
        sent.append(kwargs["text"])

    monkeypatch.setattr("app.auth.deps.send_email", capture)
    first = await login(client, domain[0])
    second = await login(client, domain[0])
    legacy = await get_jwt_strategy().write_token(domain[0])
    response = await client.post(
        "/api/v1/auth/forgot-password", json={"email": domain[0].email}
    )
    assert response.status_code == 202
    link = next(line for line in sent[0].splitlines() if "token=" in line)
    token = parse_qs(urlsplit(link).query)["token"][0]
    endpoint = "/api/v1/auth/reset-password"
    response = await client.post(endpoint, json={"token": token, "password": "short"})
    assert response.status_code == 400
    await check_access(client, first["access_token"], 200)
    new_password = PASSWORD + "-new"
    response = await client.post(
        endpoint, json={"token": token, "password": new_password}
    )
    assert response.status_code == 200
    await check_access(client, legacy, 401)
    await check_revoked(client, first)
    await check_revoked(client, second)
    new = await login(client, domain[0], new_password)
    await check_access(client, new["access_token"], 200)


async def test_account_deletion_removes_sessions(client, domain):
    first = await login(client, domain[0])
    second = await login(client, domain[0])
    response = await client.post(
        ME + "/deletion-requests",
        headers=bearer(first["access_token"]),
        json={"password": PASSWORD},
    )
    assert response.status_code == 202
    await check_revoked(client, second)
    async with AsyncSessionLocal() as db:
        assert await db.scalar(select(AuthSession)) is None


async def test_expiry_cleanup_and_inactive_user(client, domain):
    first = await login(client, domain[0])
    async with AsyncSessionLocal() as db:
        await db.execute(
            update(AuthSession).values(
                expires_at=auth_session._now() - timedelta(seconds=1)
            )
        )
        await db.commit()
    await check_revoked(client, first)
    second = await login(client, domain[0])
    await cleanup_expired_sessions()
    await check_access(client, second["access_token"], 200)
    async with AsyncSessionLocal() as db:
        assert len((await db.scalars(select(AuthSession))).all()) == 1
        user = await db.get(User, domain[0].id)
        user.is_active = False
        await db.commit()
    await check_revoked(client, second)


async def test_expired_signed_refresh_cannot_revive_session(
    client, domain, monkeypatch
):
    old_time = auth_session._now() - timedelta(days=settings.AUTH_REFRESH_TTL_DAYS + 1)
    with monkeypatch.context() as patch:
        patch.setattr(auth_session, "_now", lambda: old_time)
        old = await login(client, domain[0])
    # Even if the database deadline is later, the signed deadline is binding.
    async with AsyncSessionLocal() as db:
        await db.execute(
            update(AuthSession).values(
                expires_at=auth_session._now() + timedelta(days=1)
            )
        )
        await db.commit()
    await check_revoked(client, old)


async def test_login_with_stale_password_cannot_open_session(
    client, domain, monkeypatch
):
    original_lock = UserDatabase.lock_credentials

    async def reset_before_lock(self, user):
        # Another transaction changed the password after local verification.
        async with AsyncSessionLocal() as db:
            current = await db.get(User, user.id)
            current.hashed_password = PasswordHelper().hash(PASSWORD + "-changed")
            await db.commit()
        return await original_lock(self, user)

    monkeypatch.setattr(UserDatabase, "lock_credentials", reset_before_lock)
    response = await client.post(
        JWT + "/login", data={"username": domain[0].email, "password": PASSWORD}
    )
    assert response.status_code == 400
    assert response.json() == {"detail": "LOGIN_BAD_CREDENTIALS"}
    async with AsyncSessionLocal() as db:
        assert await db.scalar(select(AuthSession)) is None


def test_openapi_session_contract():
    paths = app.openapi()["paths"]
    for endpoint in ("/login", "/refresh"):
        response = paths[JWT + endpoint]["post"]["responses"]["200"]
        assert response["content"]["application/json"]["schema"]["$ref"].endswith(
            "/TokenPair"
        )
    assert "204" in paths[JWT + "/logout"]["post"]["responses"]
    assert not paths[JWT + "/refresh"]["post"].get("security")
