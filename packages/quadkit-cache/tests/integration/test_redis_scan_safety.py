"""Real Redis scan/delete honors both literal namespace prefixes."""

from __future__ import annotations

import os
from uuid import uuid4

import pytest

from quadkit.cache.backends.redis.backend import RedisCacheBackend
from quadkit.cache.config import CacheOperationConfig
from quadkit.cache.stores.redis_state import RedisStateStore


@pytest.mark.integration
@pytest.mark.asyncio
async def test_scan_deletes_only_literal_double_prefix_and_selected_pattern():
    url = os.environ.get("QUADKIT_TEST_REDIS_URL")
    if not url:
        pytest.skip("live Redis required")
    redis = pytest.importorskip("redis.asyncio")
    client = redis.from_url(url)
    nonce = uuid4().hex
    outer = f"outer[{nonce}]*:"
    inner = "tenant?[*]\\"
    store = RedisStateStore(client=client, prefix=outer)
    backend = RedisCacheBackend(store, CacheOperationConfig(key_prefix=inner))
    raw_other_store = f"outer{nonce}ZZ:other:key"
    raw_other_cache = outer + "tenantX:keep"
    keys = [
        outer + inner + ":group:a",
        outer + inner + ":group:b",
        outer + inner + ":keep",
        raw_other_store,
        raw_other_cache,
    ]
    try:
        for key in ("group:a", "group:b", "keep"):
            assert (await backend.set(key, key)).is_ok()
        await client.set(raw_other_store, "other")
        await client.set(raw_other_cache, "other")
        assert (await backend.delete_pattern("group:*")).unwrap() == 2
        assert (await backend.exists("keep")).unwrap() is True
        assert await client.get(raw_other_store) == b"other"
        assert await client.get(raw_other_cache) == b"other"
        assert (await backend.clear()).is_ok()
        assert (await backend.exists("keep")).unwrap() is False
        assert await client.get(raw_other_store) == b"other"
        assert await client.get(raw_other_cache) == b"other"
    finally:
        await client.delete(*keys)
        await client.aclose()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_scan_cursor_walks_larger_namespace():
    url = os.environ.get("QUADKIT_TEST_REDIS_URL")
    if not url:
        pytest.skip("live Redis required")
    redis = pytest.importorskip("redis.asyncio")
    client = redis.from_url(url)
    prefix = "scan-large-" + uuid4().hex
    backend = RedisCacheBackend(
        RedisStateStore(client=client), CacheOperationConfig(key_prefix=prefix)
    )
    keys = [f"{prefix}:batch:{i:04d}" for i in range(750)]
    untouched = f"{prefix}:keep"
    try:
        await client.mset(dict.fromkeys([*keys, untouched], "data"))
        assert (await backend.delete_pattern("batch:*")).unwrap() == 750
        assert await client.exists(untouched) == 1
        assert await client.exists(*keys) == 0
    finally:
        await client.delete(*keys, untouched)
        await client.aclose()
