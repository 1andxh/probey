import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from src import app
from src.auth.service import auth_service
from src.core.redis import token_blocklist
from src.db.session import get_session
from src.mail.dependency import get_mail_service
from src.monitor.models import Monitor
from src.users.models import User
from src.users.schemas import GoogleUser
from src.users.service import oauth_service, user_service

from .conftest import TestingSessionLocal

EMAIL = "owner@example.com"
ATTACKER = {"name": "Attacker", "email": EMAIL, "password": "attackers-password"}


class FakeRedis:
    def __init__(self):
        self.names = set()

    async def set(self, name, value, ex=None):
        self.names.add(name)

    async def get(self, name):
        return "" if name in self.names else None


class FakeMail:
    async def send_on_signup(self, user):
        pass


@pytest_asyncio.fixture()
async def client(override_get_session, monkeypatch):
    # The shared override doesn't commit, but here requests build on each other.
    async def committing_session():
        async with TestingSessionLocal() as session:
            yield session
            await session.commit()

    app.dependency_overrides[get_session] = committing_session
    monkeypatch.setattr(token_blocklist, "blocklist", FakeRedis())
    app.dependency_overrides[get_mail_service] = FakeMail
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://localhost") as client:
        yield client


async def _attacker_registers(client) -> dict:
    response = await client.post("/auth/register", json=ATTACKER)
    assert response.status_code == 201
    return response.json()


async def _owner_signs_in_with_google(session) -> User:
    google_user = GoogleUser(sub="owners-google-id", email=EMAIL, name="Owner")
    user = await oauth_service.handler_google_user(google_user, session)
    await session.commit()
    return user


async def _me(client, token):
    return await client.get("/auth/me", headers={"Authorization": f"Bearer {token}"})


@pytest.mark.asyncio
async def test_attackers_password_stops_working(client, db_session):
    await _attacker_registers(client)
    assert (await client.post("/auth/login", json=ATTACKER)).status_code == 200

    await _owner_signs_in_with_google(db_session)

    response = await client.post("/auth/login", json=ATTACKER)

    assert response.status_code == 401


@pytest.mark.asyncio
async def test_attackers_tokens_stop_working(client, db_session):
    tokens = await _attacker_registers(client)
    assert (await _me(client, tokens["access_token"])).status_code == 200

    await _owner_signs_in_with_google(db_session)

    assert (await _me(client, tokens["access_token"])).status_code == 401
    refreshed = await client.post(
        "/auth/refresh",
        headers={"Authorization": f"Bearer {tokens['refresh_token']}"},
    )
    # Renewing must not help either.
    if refreshed.status_code == 200:
        token = refreshed.json()["access_token"]
        assert (await _me(client, token)).status_code == 401


@pytest.mark.asyncio
async def test_owner_gets_a_working_account(client, db_session):
    await _attacker_registers(client)
    owner = await _owner_signs_in_with_google(db_session)

    response = await _me(client, auth_service.generate_token_pair(owner).access_token)

    assert response.status_code == 200
    assert response.json()["email"] == EMAIL
    assert response.json()["name"] == "Owner"
    assert response.json()["is_verified"] is True
    assert (await _owner_signs_in_with_google(db_session)).id == owner.id


@pytest.mark.asyncio
async def test_unverified_accounts_monitors_are_kept(client, db_session):
    await _attacker_registers(client)
    unverified = await user_service.get_user_by_email(EMAIL, db_session)
    monitor = Monitor(name="Site", url="https://example.com", owner_id=unverified.id)
    db_session.add(monitor)
    await db_session.commit()

    owner = await _owner_signs_in_with_google(db_session)

    await db_session.refresh(monitor)
    assert monitor.owner_id == owner.id


@pytest.mark.asyncio
async def test_verified_account_is_linked_not_replaced(client, db_session):
    await _attacker_registers(client)
    verified = await user_service.get_user_by_email(EMAIL, db_session)
    verified.is_verified = True
    await db_session.commit()

    owner = await _owner_signs_in_with_google(db_session)

    assert owner.id == verified.id
    # It's their own password, since they proved they own the email.
    assert (await client.post("/auth/login", json=ATTACKER)).status_code == 200


@pytest.mark.asyncio
async def test_google_only_account_rejects_passwords(client, db_session):
    await _owner_signs_in_with_google(db_session)

    assert (await client.post("/auth/login", json=ATTACKER)).status_code == 401
