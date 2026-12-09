"""Compare TTL semantics with real Redis, not just Redis-shaped fakes."""

import os
from uuid import uuid4

import pytest

from quadkit.cache.backends.memory_state import MemoryStateStore
from quadkit.cache.stores.redis_state import RedisStateStore

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("QUADKIT_TEST_REDIS_URL"), reason="live Redis required"
    ),
]


async def test_invalid_ttls_preserve_both_memory_and_redis_values():
    import redis.asyncio as redis

    client = redis.from_url(os.environ["QUADKIT_TEST_REDIS_URL"])
    key = "memory-ttl-contract-" + uuid4().hex
    stores = [MemoryStateStore(), RedisStateStore(client=client)]
    try:
        for store in stores:
            assert await store.set(key, "old", ttl=30) is None
            for invalid in (0, -1, True, False, 1.5, "30"):
                with pytest.raises(ValueError, match=r"[tT][tT][lL]"):
                    await store.set(key, "new", invalid)
                with pytest.raises(ValueError, match=r"[tT][tT][lL]"):
                    await store.expire(key, invalid)
                assert await store.get(key) == "old"
            assert await store.expire(key, 60) is True
            assert 0 <= await store.ttl(key) <= 60
            assert await store.delete(key) is True
            assert await store.expire(key, 30) is False
    finally:
        await client.delete(key)
        await client.aclose()
