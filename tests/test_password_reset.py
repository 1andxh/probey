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
from tests.conftest import TestingSessionLocal

NEW_PASSWORD = "new-password-123"
RESET_BODY = {"new_password": NEW_PASSWORD, "confirm_new_password": NEW_PASSWORD}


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


@pytest.mark.asyncio
async def test_emailed_link_resets_password(reset_client, test_user, monkeypatch):
    sent = []

    async def _capture(message):
        sent.append(message)

    monkeypatch.setattr(mail, "send_message", _capture)
    email = test_user.email

    response = await reset_client.post("/auth/request-password-reset/", json={"email": email})
    assert response.status_code == 200

    link = re.search(r'href="([^"]*reset-password/[^"]+)"', sent[0].body).group(1)
    # The link opens the frontend form, which then POSTs the token to the API.
    prefix = f"{settings.frontend_url}/reset-password/"
    assert link.startswith(prefix)
    token = unquote(link.removeprefix(prefix))

    response = await reset_client.post(f"/auth/reset-password/{token}", json=RESET_BODY)
    assert response.status_code == 200

    async def login(password):
        body = {"email": email, "password": password}
        return (await reset_client.post("/auth/login", json=body)).status_code

    assert await login(NEW_PASSWORD) == 200
    assert await login("old-password-123") == 401


@pytest.mark.asyncio
async def test_verification_token_cannot_reset_password(reset_client, test_user):
    token = mail_utils.create_email_verification_token({"email": test_user.email})

    response = await reset_client.post(f"/auth/reset-password/{token}", json=RESET_BODY)

    assert response.status_code == 401
