import re
from urllib.parse import unquote

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from src import app
from src.auth.utils import hash_password
from src.config import settings
from src.db.session import get_session
from src.mail.config import mail
from src.mail.utils import mail_utils
from src.users.models import User
from src.users.service import user_service
from tests.conftest import TestingSessionLocal

NEW_PASSWORD = "new-password-123"


@pytest_asyncio.fixture()
async def reset_client(test_user, db_session):
    test_user.hashed_password = hash_password("old-password-123")
    await db_session.commit()

    # Commits like the real get_session, so the login sees the new password.
    async def _session():
        async with TestingSessionLocal() as session:
            yield session
            await session.commit()

    app.dependency_overrides[get_session] = _session
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://localhost") as client:
        yield client
    app.dependency_overrides.clear()


@pytest.fixture()
def sent(monkeypatch):
    messages = []

    async def _capture(message):
        messages.append(message)

    monkeypatch.setattr(mail, "send_message", _capture)
    return messages


async def _request_token(client, email, sent) -> str:
    response = await client.post("/auth/request-password-reset/", json={"email": email})
    assert response.status_code == 200

    link = re.search(r'href="([^"]*reset-password/[^"]+)"', sent[-1].body).group(1)
    # The link opens the frontend form, which then POSTs the token to the API.
    prefix = f"{settings.frontend_url}/reset-password/"
    assert link.startswith(prefix)
    return unquote(link.removeprefix(prefix))


async def _reset(client, token, password=NEW_PASSWORD, confirm=None):
    body = {"new_password": password, "confirm_new_password": confirm or password}
    return await client.post(f"/auth/reset-password/{token}", json=body)


async def _login(client, email, password) -> int:
    response = await client.post("/auth/login", json={"email": email, "password": password})
    return response.status_code


@pytest.mark.asyncio
async def test_emailed_link_resets_password(reset_client, test_user, sent):
    token = await _request_token(reset_client, test_user.email, sent)

    assert (await _reset(reset_client, token)).status_code == 200

    assert await _login(reset_client, test_user.email, NEW_PASSWORD) == 200
    assert await _login(reset_client, test_user.email, "old-password-123") == 401


@pytest.mark.asyncio
async def test_reset_link_works_once(reset_client, test_user, sent):
    token = await _request_token(reset_client, test_user.email, sent)
    assert (await _reset(reset_client, token)).status_code == 200

    response = await _reset(reset_client, token, "attacker-password")

    assert response.status_code == 400
    assert response.json()["detail"] == "Reset link is invalid or has already been used"
    assert await _login(reset_client, test_user.email, NEW_PASSWORD) == 200


@pytest.mark.asyncio
async def test_reset_invalidates_other_outstanding_links(reset_client, test_user, sent):
    first = await _request_token(reset_client, test_user.email, sent)
    second = await _request_token(reset_client, test_user.email, sent)
    assert (await _reset(reset_client, second)).status_code == 200

    assert (await _reset(reset_client, first, "attacker-password")).status_code == 400


@pytest.mark.asyncio
async def test_mismatched_passwords_do_not_use_up_link(reset_client, test_user, sent):
    token = await _request_token(reset_client, test_user.email, sent)

    assert (await _reset(reset_client, token, confirm="something-else")).status_code == 400
    assert (await _reset(reset_client, token)).status_code == 200


@pytest.mark.asyncio
async def test_google_user_can_set_first_password_once(reset_client, test_user, db_session, sent):
    test_user.hashed_password = None
    await db_session.commit()
    token = await _request_token(reset_client, test_user.email, sent)

    assert (await _reset(reset_client, token)).status_code == 200
    assert (await _reset(reset_client, token, "attacker-password")).status_code == 400


@pytest.mark.asyncio
async def test_unknown_email_gets_same_response_but_no_mail(reset_client, test_user, sent):
    async def request(email):
        return await reset_client.post("/auth/request-password-reset/", json={"email": email})

    known = await request(test_user.email)
    assert len(sent) == 1
    unknown = await request("nobody@example.com")

    assert len(sent) == 1
    assert (unknown.status_code, unknown.json()) == (known.status_code, known.json())


@pytest.mark.asyncio
async def test_simultaneous_resets_only_one_wins(reset_client, test_user):
    # Both requests read the old hash before either one writes.
    old_hash = test_user.hashed_password

    async with TestingSessionLocal() as session:
        for new_hash, expected in [("winner", True), ("loser", False)]:
            stale = User(id=test_user.id, hashed_password=old_hash)
            assert await user_service._reset_password(stale, new_hash, session) is expected
            await session.commit()

        user = await session.get(User, test_user.id)
        assert user.hashed_password == "winner"


@pytest.mark.asyncio
async def test_verification_token_cannot_reset_password(reset_client, test_user):
    token = mail_utils.create_email_verification_token({"email": test_user.email})

    assert (await _reset(reset_client, token)).status_code == 401
