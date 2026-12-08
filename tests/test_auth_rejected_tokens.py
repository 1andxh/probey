import base64
import json
import logging
from datetime import datetime, timedelta, timezone

import jwt
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from src import app
from src.auth.utils import JWT_ALGORITHM, JWT_SECRET
from src.mail.utils import mail_utils


@pytest_asyncio.fixture()
async def anon_client(override_get_session):
    """Client with real auth: the shared `client` fixture bypasses token checks."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://localhost") as client:
        yield client


def _payload() -> dict:
    return {
        "user": {"email": "test@example.com", "user_id": "x"},
        "exp": int((datetime.now(timezone.utc) + timedelta(hours=1)).timestamp()),
        "jti": "x",
        "refresh": False,
    }


def _wrong_secret_token() -> str:
    return jwt.encode(_payload(), "another-secret-" * 4, algorithm=JWT_ALGORITHM)


def _alg_none_token() -> str:
    def b64(data: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()

    return f"{b64({'alg': 'none', 'typ': 'JWT'})}.{b64(_payload())}."


def _expired_token() -> str:
    return jwt.encode(_payload() | {"exp": 1}, JWT_SECRET, algorithm=JWT_ALGORITHM)


def _tamper(token: str) -> str:
    # The last base64 character carries only 4 signature bits, so an arbitrary
    # swap can decode to the same bytes. "A" and "E" always differ.
    return token[:-1] + ("E" if token[-1] == "A" else "A")


def _assert_quiet(caplog, token: str):
    """Nothing Sentry would turn into an issue, and no token or traceback in the logs."""
    for record in caplog.records:
        assert record.levelno < logging.ERROR
        assert record.exc_info is None
        # httpx logs the request URL itself, which contains the token in tests.
        if record.name != "httpx":
            assert token not in record.getMessage()


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/admin/users", "/auth/me"])
@pytest.mark.parametrize(
    "make_token",
    [_wrong_secret_token, _alg_none_token, _expired_token, lambda: "abc"],
    ids=["wrong-secret", "alg-none", "expired", "garbage"],
)
async def test_rejected_jwt_is_quiet_401(anon_client, test_user, caplog, path, make_token):
    token = make_token()
    caplog.set_level(logging.INFO)

    response = await anon_client.get(path, headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 401
    _assert_quiet(caplog, token)


@pytest.mark.asyncio
@pytest.mark.parametrize("tampered", [False, True], ids=["malformed", "tampered"])
async def test_rejected_verification_token_is_quiet_400(anon_client, test_user, caplog, tampered):
    token = "notatoken"
    if tampered:
        token = _tamper(mail_utils.create_email_verification_token({"email": test_user.email}))
    caplog.set_level(logging.INFO)

    response = await anon_client.get(f"/auth/verify-user/{token}")

    assert response.status_code == 400
    assert response.json()["detail"] == "Invalid or expired verification link"
    _assert_quiet(caplog, token)
    assert any("Rejected verification token" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_rejected_password_reset_token_keeps_401(anon_client, caplog):
    caplog.set_level(logging.INFO)

    response = await anon_client.post(
        "/auth/reset-password/notatoken",
        json={"new_password": "Password123!", "confirm_new_password": "Password123!"},
    )

    assert response.status_code == 401
    assert response.json()["detail"] == "Could not verify token"
    _assert_quiet(caplog, "notatoken")


@pytest.mark.asyncio
async def test_expired_verification_token_keeps_401(anon_client, test_user, caplog, monkeypatch):
    token = mail_utils.create_email_verification_token({"email": test_user.email})
    real_loads = mail_utils.email_serializer.loads
    monkeypatch.setattr(
        mail_utils.email_serializer, "loads", lambda t, max_age: real_loads(t, max_age=-1)
    )
    caplog.set_level(logging.INFO)

    response = await anon_client.get(f"/auth/verify-user/{token}")

    assert response.status_code == 401
    assert response.json()["detail"] == "Token has expired"
    _assert_quiet(caplog, token)
