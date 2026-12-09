"""Real cache adapters do not return corrupt progress fields as valid records."""

import os
from uuid import uuid4

import pytest

from quadkit.contracts.infra.tasks import TaskQueueError
from quadkit.tasks.progress.cache_backend import CacheBackendProgressStore
from quadkit.tasks.progress.core import ProgressInfo


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["memory", "redis"])
async def test_corrupt_progress_with_real_cache(backend):
    """Reject malformed records without deleting them on real cache backends."""
    from quadkit.cache.config import CacheOperationConfig

    prefix = "qk-progress-shape-" + uuid4().hex
    client = None
    if backend == "redis":
        url = os.getenv("QUADKIT_TEST_REDIS_URL")
        if not url:
            pytest.skip("QUADKIT_TEST_REDIS_URL is required")
        redis = pytest.importorskip("redis.asyncio")
        from quadkit.cache.backends.redis.backend import RedisCacheBackend
        from quadkit.cache.stores.redis_state import RedisStateStore

        client = redis.from_url(url)
        cache = RedisCacheBackend(
            RedisStateStore(client=client), CacheOperationConfig(key_prefix=prefix)
        )
    else:
        from quadkit.cache.backends.memory.backend import MemoryCacheBackend

        cache = MemoryCacheBackend(CacheOperationConfig(key_prefix=prefix))
    store = CacheBackendProgressStore(cache)
    key = "quadkit:task:progress:id"
    try:
        await store.save(ProgressInfo(job_id="id", current=1, total=2))
        assert (await store.get("id")).current == 1
        result = await cache.set(key, '{"job_id":"id","current":"not-a-number"}')
        assert result.is_ok()
        with pytest.raises(TaskQueueError, match="Invalid task progress data"):
            await store.get("id")
        raw = await cache.get(key)
        assert "not-a-number" in raw.unwrap()
    finally:
        await cache.delete(key)
        if client is not None:
            await client.aclose()
