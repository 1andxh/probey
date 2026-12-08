from urllib.parse import parse_qs, urlparse

import pytest
import pytest_asyncio
from fastapi.responses import RedirectResponse
from httpx import ASGITransport, AsyncClient

from src import app
from src.auth.utils import challenge_for, decode_token, oauth
from src.core.redis import sign_in_codes

VERIFIER = "the-secret-only-this-browser-knows"


class FakeRedis:
    def __init__(self):
        self.values = {}
        self.ttl = {}

    async def set(self, name, value, ex=None):
        self.values[name] = value
        self.ttl[name] = ex

    async def getdel(self, name):
        return self.values.pop(name, None)


@pytest.fixture()
def codes(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(sign_in_codes, "client", fake)
    return fake


@pytest_asyncio.fixture()
async def browser(override_get_session, codes, monkeypatch):
    async def authorize_redirect(request, redirect_uri):
        return RedirectResponse("https://accounts.google.com")

    async def authorize_access_token(request):
        return {"userinfo": {"sub": "1", "email": "g@example.com", "name": "G"}}

    google = oauth.google
    monkeypatch.setattr(google, "authorize_redirect", authorize_redirect)
    monkeypatch.setattr(google, "authorize_access_token", authorize_access_token)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://localhost") as client:
        yield client


async def _sign_in_with_google(browser) -> str:
    """Goes through Google and returns the code the frontend is sent back with."""
    await browser.get("/auth/google", params={"challenge": challenge_for(VERIFIER)})
    response = await browser.get("/auth/callback/google")
    query = parse_qs(urlparse(response.headers["location"]).query)
    assert list(query) == ["code"]
    return query["code"][0]


async def _exchange(browser, code, verifier=VERIFIER):
    return await browser.post(
        "/auth/google/exchange", json={"code": code, "verifier": verifier}
    )


def test_challenge_matches_the_pkce_standard():
    # The example in RFC 7636, appendix B. The frontend must produce the same.
    assert (
        challenge_for("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk")
        == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
    )


@pytest.mark.asyncio
async def test_the_browser_that_started_gets_tokens(browser):
    response = await _exchange(browser, await _sign_in_with_google(browser))

    assert response.status_code == 200
    assert response.json()["user"]["email"] == "g@example.com"
    payload = decode_token(response.json()["access_token"])
    assert payload["user"]["email"] == "g@example.com"


@pytest.mark.asyncio
async def test_another_browser_cannot_use_the_code(browser):
    code = await _sign_in_with_google(browser)

    response = await _exchange(browser, code, verifier="someone-elses-secret")

    assert response.status_code == 400
    assert "access_token" not in response.json()


@pytest.mark.asyncio
async def test_a_code_works_once(browser):
    code = await _sign_in_with_google(browser)

    assert (await _exchange(browser, code)).status_code == 200
    assert (await _exchange(browser, code)).status_code == 400


@pytest.mark.asyncio
async def test_codes_expire(browser, codes):
    await _sign_in_with_google(browser)

    assert list(codes.ttl.values()) == [60]


@pytest.mark.asyncio
async def test_unknown_code_is_rejected(browser):
    assert (await _exchange(browser, "made-up")).status_code == 400


@pytest.mark.asyncio
@pytest.mark.parametrize("params", [{}, {"challenge": ""}, {"challenge": "too-short"}])
async def test_sign_in_must_start_with_a_challenge(browser, params):
    response = await browser.get("/auth/google", params=params)

    assert response.status_code in (400, 422)


@pytest.mark.asyncio
async def test_callback_without_a_started_sign_in_is_rejected(browser):
    assert (await browser.get("/auth/callback/google")).status_code == 400
