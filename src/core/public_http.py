"""An HTTP client for URLs that users type in.

Probey fetches from inside its own network, so without this a user could point it
at things only Probey can reach: Redis, other containers, cloud metadata (SSRF).
"""

import asyncio
import ipaddress
import socket

import httpx


class BlockedAddress(httpx.ConnectError):
    """The host resolves to an address that isn't on the public internet."""


def is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


class PublicOnlyTransport(httpx.AsyncBaseTransport):
    """Resolves the host, refuses private addresses, and connects to what it checked.

    Connecting to the checked address matters: looking the name up a second time
    would let a hostile DNS server answer with a private address the second time.
    """

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self._inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.raw_host.decode("ascii")
        addresses = await self._resolve(request, host)

        if not all(is_public(address) for address in addresses):
            raise BlockedAddress("Address is not public", request=request)

        error: httpx.TransportError | None = None
        for address in addresses:
            try:
                return await self._inner.handle_async_request(
                    httpx.Request(
                        request.method,
                        request.url.copy_with(host=address),
                        headers=request.headers,  # keeps the original Host
                        stream=request.stream,
                        # Check the certificate against the name, not the address.
                        extensions={**request.extensions, "sni_hostname": host},
                    )
                )
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                error = exc
        raise error or httpx.ConnectError("Host has no addresses", request=request)

    async def _resolve(self, request: httpx.Request, host: str) -> list[str]:
        timeout = request.extensions.get("timeout", {}).get("connect")
        try:
            async with asyncio.timeout(timeout):
                found = await asyncio.get_running_loop().getaddrinfo(
                    host, request.url.port, type=socket.SOCK_STREAM
                )
        except TimeoutError as exc:
            raise httpx.ConnectTimeout("DNS lookup timed out", request=request) from exc
        except (OSError, UnicodeError) as exc:
            raise httpx.ConnectError(str(exc), request=request) from exc
        # IPv4 first, because the server may have no IPv6 route. dict removes repeats.
        found.sort(key=lambda info: info[0] != socket.AF_INET)
        return list(dict.fromkeys(info[4][0] for info in found))

    async def aclose(self) -> None:
        await self._inner.aclose()


def public_only_client() -> httpx.AsyncClient:
    # Connections are never reused. The pool identifies them by address, so two
    # sites sharing an address (common behind a CDN) could get each other's.
    limits = httpx.Limits(max_connections=100, max_keepalive_connections=0)
    # trust_env=False: a proxy set in the environment would bypass the transport.
    return httpx.AsyncClient(
        transport=PublicOnlyTransport(httpx.AsyncHTTPTransport(limits=limits, trust_env=False)),
        trust_env=False,
    )
