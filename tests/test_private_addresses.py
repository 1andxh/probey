import asyncio
import socket
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio

import src
from src.core.checker import check_monitor
from src.core.redis import rate_limiter


@pytest_asyncio.fixture()
async def internal_server():
    """A real server on loopback, standing in for something only Probey can reach."""
    server = SimpleNamespace(hits=0)

    async def respond(reader, writer):
        server.hits += 1
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        await writer.drain()
        writer.close()

    listener = await asyncio.start_server(respond, "127.0.0.1", 0)
    server.port = listener.sockets[0].getsockname()[1]
    yield server
    listener.close()


@pytest.fixture()
def resolve_to(monkeypatch):
    """Make every hostname resolve to the given addresses, with no real DNS."""

    def _resolve_to(*addresses):
        async def getaddrinfo(self, host, port, **kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port)) for a in addresses]

        monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", getaddrinfo)

    return _resolve_to


@pytest.mark.asyncio
async def test_quick_check_cannot_reach_loopback(client, internal_server, monkeypatch):
    async def allow(*args, **kwargs):
        return True

    monkeypatch.setattr(rate_limiter, "is_allowed", allow)

    response = await client.get(
        "/quick-check", params={"url": f"http://127.0.0.1:{internal_server.port}"}
    )

    assert internal_server.hits == 0
    assert response.status_code == 400


@pytest.mark.asyncio
async def test_worker_cannot_reach_loopback(internal_server, monkeypatch):
    results = []

    async def check_once(client, app):
        monitor = SimpleNamespace(url=f"http://127.0.0.1:{internal_server.port}")
        results.append(await check_monitor(monitor, client))

    monkeypatch.setattr(src, "worker", check_once)
    async with src.lifespan(src.app):
        await asyncio.sleep(0.2)

    assert internal_server.hits == 0
    assert results[0].is_up is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "addresses",
    [
        ["127.0.0.1"],
        ["10.0.0.5"],
        ["172.17.0.2"],  # Docker's default network
        ["192.168.1.1"],
        ["169.254.169.254"],  # cloud metadata
        ["100.64.0.1"],
        ["0.0.0.0"],
        ["224.0.0.1"],
        ["::1"],
        ["fd00::1"],
        ["fe80::1"],
        ["::ffff:127.0.0.1"],  # IPv4 wearing an IPv6 coat
        ["93.184.216.34", "127.0.0.1"],  # one good address doesn't excuse a bad one
    ],
)
async def test_hostname_resolving_to_private_address_is_blocked(resolve_to, addresses):
    from src.core.public_http import PublicOnlyTransport

    resolve_to(*addresses)
    sent = []
    inner = httpx.MockTransport(lambda request: sent.append(request) or httpx.Response(200))

    async with httpx.AsyncClient(transport=PublicOnlyTransport(inner)) as client:
        with pytest.raises(httpx.ConnectError):
            await client.get("https://innocent.example")

    assert sent == []


@pytest.mark.asyncio
async def test_connects_to_the_address_that_was_checked(resolve_to):
    """Resolving again when connecting would let DNS change its answer in between."""
    from src.core.public_http import PublicOnlyTransport

    resolve_to("93.184.216.34")
    sent = []
    inner = httpx.MockTransport(lambda request: sent.append(request) or httpx.Response(200))

    async with httpx.AsyncClient(transport=PublicOnlyTransport(inner)) as client:
        response = await client.get("https://example.com/status")

    assert response.status_code == 200
    assert sent[0].url.host == "93.184.216.34"
    assert sent[0].url.path == "/status"
    # The site still sees its own name, and its certificate is checked against it.
    assert sent[0].headers["host"] == "example.com"
    assert sent[0].extensions["sni_hostname"] == "example.com"


@pytest.mark.asyncio
async def test_tries_the_next_address_when_one_is_unreachable(resolve_to):
    from src.core.public_http import PublicOnlyTransport

    resolve_to("93.184.216.34", "93.184.216.35")

    def handler(request):
        if request.url.host == "93.184.216.34":
            raise httpx.ConnectError("unreachable", request=request)
        return httpx.Response(200)

    transport = PublicOnlyTransport(httpx.MockTransport(handler))
    async with httpx.AsyncClient(transport=transport) as client:
        assert (await client.get("https://example.com")).status_code == 200


@pytest.mark.asyncio
async def test_slow_dns_times_out(monkeypatch):
    from src.core.public_http import PublicOnlyTransport

    async def getaddrinfo(self, *args, **kwargs):
        await asyncio.sleep(5)

    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", getaddrinfo)
    transport = PublicOnlyTransport(httpx.MockTransport(lambda r: httpx.Response(200)))
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(httpx.ConnectTimeout):
            await client.get("https://example.com", timeout=0.1)
