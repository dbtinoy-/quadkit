"""Redis Lua counts concurrent requests even when their timestamps coincide."""

import asyncio
from datetime import UTC, datetime
import os
from uuid import uuid4

import pytest
from starlette.requests import Request

from quadkit.contracts.exceptions import RateLimitError
import quadkit.web.middleware.rate_limit_strategies as module
from quadkit.web.middleware.rate_limit_strategies import RateLimiter


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.skipif(
    not os.environ.get("QUADKIT_TEST_REDIS_URL"), reason="live Redis required"
)
async def test_same_timestamp_requests_counted_individually(monkeypatch):
    import redis.asyncio as redis

    client = redis.from_url(os.environ["QUADKIT_TEST_REDIS_URL"])
    host = "test-" + uuid4().hex
    key = f"rate_limit:ip:{host}"
    monkeypatch.setattr(
        module.ambient_clock, "now", lambda: datetime(2026, 1, 1, tzinfo=UTC)
    )
    limiter = RateLimiter(redis_client=client)

    def request():
        return Request(
            {
                "type": "http",
                "path": "/",
                "method": "GET",
                "headers": [],
                "query_string": b"",
                "client": (host, 1),
            }
        )

    try:
        results = await asyncio.gather(
            *(
                limiter.check_rate_limit(request(), max_requests=4, window_seconds=60)
                for _ in range(32)
            ),
            return_exceptions=True,
        )
        assert sum(item is None for item in results) == 4
        assert sum(isinstance(item, RateLimitError) for item in results) == 28
        assert await client.zcard(key) == 4
        assert 0 < await client.ttl(key) <= 60
    finally:
        await client.delete(key)
        await client.aclose()
