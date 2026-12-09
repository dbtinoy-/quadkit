"""Result listing parity on actual cache implementations."""

from __future__ import annotations

import os
from uuid import uuid4

import pytest

from quadkit.tasks.models.job import JobResult
from quadkit.tasks.results import CacheBackendResultStore, InMemoryResultStore


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["memory", "redis"])
async def test_listing_limits_and_order_on_real_backends(backend):
    """Compare memory results with real memory and Redis cache adapters."""
    from quadkit.cache.config import CacheOperationConfig

    config = CacheOperationConfig(key_prefix="limit-" + uuid4().hex)
    client = None
    if backend == "redis":
        if not os.environ.get("QUADKIT_TEST_REDIS_URL"):
            pytest.skip("live Redis required")
        import redis.asyncio as redis

        from quadkit.cache.backends.redis.backend import RedisCacheBackend
        from quadkit.cache.stores.redis_state import RedisStateStore

        client = redis.from_url(os.environ["QUADKIT_TEST_REDIS_URL"])
        cache = RedisCacheBackend(RedisStateStore(client=client), config)
    else:
        from quadkit.cache.backends.memory.backend import MemoryCacheBackend

        cache = MemoryCacheBackend(config)
    stores = [InMemoryResultStore(), CacheBackendResultStore(cache)]
    try:
        for store in stores:
            await store.store("a", JobResult.ok("a"))
            await store.store("b", JobResult.fail("bad"))
            await store.store("c", JobResult.ok("c"))
            assert [item.data for item in await store.get_completed()] == ["c", "a"]
            assert [item.data for item in await store.get_completed(1)] == ["c"]
            assert len(await store.get_failed(1)) == 1
            assert await store.get_completed(-1) == []
            with pytest.raises(ValueError, match="limit"):
                await store.get_failed(1.5)
    finally:
        for key in ("a", "b", "c", "__index__"):
            await cache.delete("quadkit:task:result:" + key)
        if client:
            await client.aclose()
