from datetime import timedelta

import jwt
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from src import app
from src.auth.service import auth_service
from src.auth.utils import (
    JWT_ALGORITHM,
    JWT_SECRET,
    REFRESH_TOKEN_EXPIRY_DAYS,
    create_access_token,
    decode_token,
)
from src.core.redis import token_blocklist


class FakeRedis:
    def __init__(self):
        self.ttl = {}

    async def set(self, name, value, ex=None):
        self.ttl[name] = ex

    async def get(self, name):
        return "" if name in self.ttl else None


@pytest.fixture()
def blocklist(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(token_blocklist, "blocklist", fake)
    return fake


@pytest_asyncio.fixture()
async def auth_client(override_get_session, blocklist):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://localhost") as client:
        yield client


def _bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _me(client, token):
    return await client.get("/auth/me", headers=_bearer(token))


async def _refresh(client, token):
    return await client.post("/auth/refresh", headers=_bearer(token))


async def _logout(client, token):
    return await client.post("/auth/logout", headers=_bearer(token))


@pytest.mark.asyncio
async def test_logout_ends_only_that_session(auth_client, test_user):
    here = auth_service.generate_token_pair(test_user)
    elsewhere = auth_service.generate_token_pair(test_user)
    assert (await _me(auth_client, here.access_token)).status_code == 200

    assert (await _logout(auth_client, here.access_token)).status_code == 200

    for response in [
        await _me(auth_client, here.access_token),
        await _refresh(auth_client, here.refresh_token),
    ]:
        assert response.status_code == 401
        assert response.json()["detail"] == "Token has been revoked"
    assert (await _me(auth_client, elsewhere.access_token)).status_code == 200
    assert (await _refresh(auth_client, elsewhere.refresh_token)).status_code == 200


@pytest.mark.asyncio
async def test_logout_revokes_tokens_from_before_and_after_a_refresh(auth_client, test_user):
    old = auth_service.generate_token_pair(test_user)
    new = (await _refresh(auth_client, old.refresh_token)).json()

    await _logout(auth_client, old.access_token)

    assert (await _me(auth_client, new["access_token"])).status_code == 401
    assert (await _refresh(auth_client, new["refresh_token"])).status_code == 401


@pytest.mark.asyncio
async def test_logout_with_expired_access_token_still_ends_session(auth_client, test_user):
    pair = auth_service.generate_token_pair(test_user)
    claims = decode_token(pair.access_token) | {"exp": 1}
    expired = jwt.encode(claims, JWT_SECRET, algorithm=JWT_ALGORITHM)

    assert (await _me(auth_client, expired)).status_code == 401
    assert (await _logout(auth_client, expired)).status_code == 200

    assert (await _refresh(auth_client, pair.refresh_token)).status_code == 401


@pytest.mark.asyncio
async def test_logout_rejects_forged_token(auth_client, blocklist, test_user):
    claims = decode_token(auth_service.generate_token_pair(test_user).access_token)
    forged = jwt.encode(claims, "another-secret-" * 4, algorithm=JWT_ALGORITHM)

    assert (await _logout(auth_client, forged)).status_code == 401
    assert blocklist.ttl == {}


@pytest.mark.asyncio
async def test_session_stays_blocked_for_refresh_token_lifetime(auth_client, blocklist, test_user):
    pair = auth_service.generate_token_pair(test_user)
    sid = decode_token(pair.access_token)["sid"]

    await _logout(auth_client, pair.access_token)

    lifetime = timedelta(days=REFRESH_TOKEN_EXPIRY_DAYS).total_seconds()
    assert blocklist.ttl[f"session:{sid}"] >= lifetime


@pytest.mark.asyncio
async def test_tokens_issued_before_sessions_keep_working(auth_client, test_user):
    def legacy(refresh: bool) -> str:
        data = {"email": test_user.email, "user_id": str(test_user.id)}
        claims = decode_token(create_access_token(data, refresh=refresh))
        claims.pop("sid", None)
        return jwt.encode(claims, JWT_SECRET, algorithm=JWT_ALGORITHM)

    access = legacy(refresh=False)
    assert (await _me(auth_client, access)).status_code == 200
    assert (await _logout(auth_client, access)).status_code == 200
    assert (await _me(auth_client, access)).status_code == 401

    # Refreshing moves an old login onto a session that logout can end.
    new = (await _refresh(auth_client, legacy(refresh=True))).json()
    assert (await _logout(auth_client, new["access_token"])).status_code == 200
    assert (await _refresh(auth_client, new["refresh_token"])).status_code == 401
