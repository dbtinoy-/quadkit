"""Rate limit failures never silently become an allowed request."""

from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request

from quadkit.contracts.core.result import Err, Ok
from quadkit.web.middleware.rate_limit_strategies import (
    CacheBackendLimiter,
    MemoryLimiter,
    RateLimiter,
)


def request():
    return Request(
        {
            "type": "http",
            "path": "/",
            "method": "GET",
            "headers": [],
            "query_string": b"",
            "client": ("127.0.0.1", 1),
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [Err("private"), None, True, Ok("1"), Ok(-1), Ok(True)])
async def test_cache_read_error_or_corrupt_counter_never_allows(bad):
    cache = type("Cache", (), {})()
    cache.get = AsyncMock(return_value=bad)
    cache.set = AsyncMock()
    with pytest.raises(RuntimeError):
        await CacheBackendLimiter(cache, 60, 1).try_acquire("secret")
    cache.set.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [Err("private"), None, True, Ok(True)])
async def test_cache_write_error_never_allows(bad):
    cache = type("Cache", (), {})()
    cache.get = AsyncMock(return_value=Ok(None))
    cache.set = AsyncMock(return_value=bad)
    with pytest.raises(RuntimeError, match="outcome unknown") as caught:
        await CacheBackendLimiter(cache, 60, 1).try_acquire("secret")
    assert "secret" not in str(caught.value)
    cache.set.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad", [None, [], [True, 0], [2, 0], [1, 2], [0, -1], [1, "1"]]
)
async def test_malformed_redis_reply_does_not_allow(bad):
    redis = type("Redis", (), {"eval": AsyncMock(return_value=bad)})()
    with pytest.raises(RuntimeError, match="outcome unknown"):
        await RateLimiter(redis_client=redis).check_rate_limit(
            request(), max_requests=2, window_seconds=60
        )


@pytest.mark.parametrize(
    ("window", "limit"),
    [(0, 1), (float("nan"), 1), (float("inf"), 1), (1, 0), (1, True), (1, 1.5)],
)
def test_invalid_limit_config_rejected(window, limit):
    with pytest.raises(ValueError, match="positive"):
        MemoryLimiter(window, limit)
    with pytest.raises(ValueError, match="positive"):
        CacheBackendLimiter(object(), window, limit)


@pytest.mark.asyncio
async def test_middleware_does_not_forward_when_cache_fails():
    from quadkit.web.config.rate_limit import RateLimitConfig
    from quadkit.web.middleware.rate_limit import RateLimitMiddleware

    cache = type("Cache", (), {})()
    cache.get = AsyncMock(return_value=Err("private"))
    downstream = AsyncMock()
    middleware = RateLimitMiddleware(
        downstream,
        rate_limiter=RateLimiter(cache_backend=cache),
        config=RateLimitConfig(enabled=True, default_limit=2, default_window=60),
    )
    with pytest.raises(RuntimeError, match="cache read failed"):
        await middleware(request().scope, AsyncMock(), AsyncMock())
    downstream.assert_not_awaited()
