"""Exercise cache mutation acknowledgements against an actual Redis server."""

from __future__ import annotations

import os
from uuid import uuid4

import pytest

from quadkit.cache.backends.redis.backend import RedisCacheBackend
from quadkit.cache.config import CacheOperationConfig
from quadkit.cache.stores.redis_state import RedisStateStore


@pytest.mark.integration
@pytest.mark.asyncio
async def test_live_null_values_ttl_and_bulk_delete_counts():
    url = os.environ.get("QUADKIT_TEST_REDIS_URL")
    if not url:
        pytest.skip("live Redis required")
    redis = pytest.importorskip("redis.asyncio")
    client = redis.from_url(url)
    prefix = "cache-boundary-" + uuid4().hex
    store = RedisStateStore(client=client)
    backend = RedisCacheBackend(
        store, CacheOperationConfig(default_ttl=60, key_prefix=prefix)
    )
    try:
        assert (
            await backend.set_many({"null": None, "a": {"n": 1}, "b": "two"})
        ).is_ok()
        assert (await backend.exists("null")).unwrap() is True
        assert (await backend.get_many(["null", "a", "missing"])).unwrap() == {
            "null": None,
            "a": {"n": 1},
        }
        assert (await backend.set("a", "bad", ttl=0)).is_err()
        assert (await backend.set_many({"a": "bad"}, ttl=0)).is_err()
        assert (await backend.get("a")).unwrap() == {"n": 1}
        assert (await backend.delete("null")).unwrap() is True
        assert (await backend.delete("null")).unwrap() is False
        assert (await backend.delete_many(["a", "missing", "a", "b"])).unwrap() == 2
        assert (await backend.delete_many(["a", "b"])).unwrap() == 0
    finally:
        await client.delete(*(f"{prefix}:{key}" for key in ("null", "a", "b")))
        await client.aclose()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_concurrent_delete_returns_one_true():
    import asyncio

    url = os.environ.get("QUADKIT_TEST_REDIS_URL")
    if not url:
        pytest.skip("live Redis required")
    redis = pytest.importorskip("redis.asyncio")
    client = redis.from_url(url)
    prefix = "cache-delete-" + uuid4().hex
    backend = RedisCacheBackend(
        RedisStateStore(client=client), CacheOperationConfig(key_prefix=prefix)
    )
    try:
        assert (await backend.set("key", None)).is_ok()
        replies = await asyncio.gather(*(backend.delete("key") for _ in range(30)))
        assert all(reply.is_ok() for reply in replies)
        assert [reply.unwrap() for reply in replies].count(True) == 1
    finally:
        await client.delete(f"{prefix}:key")
        await client.aclose()
