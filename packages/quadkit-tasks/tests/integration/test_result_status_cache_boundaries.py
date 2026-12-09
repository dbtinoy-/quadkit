"""Result decoding against real memory and Redis cache backends."""

import os
from uuid import uuid4

import pytest

from quadkit.contracts.infra.tasks import TaskQueueError
from quadkit.tasks.models.job import JobResult
from quadkit.tasks.results.cache_backend import CacheBackendResultStore


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["memory", "redis"])
async def test_corrupted_success_flag_fails_closed_on_real_cache(backend):
    """Corrupt results are neither fabricated as successes nor removed."""
    from quadkit.cache.config import CacheOperationConfig

    prefix = "result-status-" + uuid4().hex
    client = None
    if backend == "redis":
        url = os.environ.get("QUADKIT_TEST_REDIS_URL")
        if not url:
            pytest.skip("QUADKIT_TEST_REDIS_URL is required")
        import redis.asyncio as redis

        from quadkit.cache.backends.redis.backend import RedisCacheBackend
        from quadkit.cache.stores.redis_state import RedisStateStore

        client = redis.from_url(url)
        cache = RedisCacheBackend(
            RedisStateStore(client=client), CacheOperationConfig(key_prefix=prefix)
        )
    else:
        from quadkit.cache.backends.memory.backend import MemoryCacheBackend

        cache = MemoryCacheBackend(CacheOperationConfig(key_prefix=prefix))
    key = "quadkit:task:result:id"
    index = "quadkit:task:result:__index__"
    store = CacheBackendResultStore(cache)
    try:
        await store.store("id", JobResult.ok({"value": 1}))
        assert (await store.get("id")).success is True
        assert (await cache.set(key, '{"success":"false","data":"private"}')).is_ok()
        with pytest.raises(TaskQueueError, match="Invalid task result data") as error:
            await store.get("id")
        assert "private" not in str(error.value)
        with pytest.raises(TaskQueueError, match="Invalid task result data"):
            await store.get_completed()
        assert (await cache.get(key)).unwrap() == '{"success":"false","data":"private"}'
        assert (await cache.get(index)).unwrap() == '["id"]'
    finally:
        await cache.delete(key)
        await cache.delete(index)
        if client:
            await client.aclose()
