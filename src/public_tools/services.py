import time

from fastapi import Request

from ..core.public_http import BlockedAddress, public_only_client
from ..core.redis import rate_limiter
from ..exceptions import InvalidURL, RateLimitExceeded
from .utils import normalize_public_url


async def get_quick_check(req: Request, url: str):
    client_ip = req.client.host if req.client else None
    key = f"rate_limit:{client_ip}"

    if not await rate_limiter.is_allowed(key, limit=5, window=60):
        raise RateLimitExceeded

    clean_url = normalize_public_url(url)
    if not clean_url:
        raise InvalidURL

    async with public_only_client() as client:
        start_time = time.perf_counter()
        try:
            response = await client.get(clean_url, timeout=5)
            latency = round((time.perf_counter() - start_time) * 1000, 2)

            return {
                "url": clean_url,
                "status_code": response.status_code,
                "latency_ms": latency,
                "is_up": response.status_code < 400,
            }
        except BlockedAddress:
            raise InvalidURL
        except Exception as e:
            return {"url": clean_url, "is_up": False, "error": str(e)}
