"""Stored None is not a missing key for operations that can report presence."""

import pytest

from quadkit.cache.backends.memory.backend import MemoryCacheBackend
from quadkit.cache.backends.memory_state import MemoryStateStore
from quadkit.cache.config import CacheOperationConfig


@pytest.mark.asyncio
async def test_stored_none_single_and_bulk_presence_and_deletion():
    cache = MemoryCacheBackend(
        CacheOperationConfig(default_ttl=None, key_prefix="scope")
    )
    assert (await cache.set("none", None)).is_ok()
    assert (await cache.get("none")).unwrap() is None  # indistinguishable from miss
    assert (await cache.exists("none")).unwrap() is True
    assert (await cache.get_many(["none", "missing"])).unwrap() == {"none": None}
    assert (await cache.delete("none")).unwrap() is True
    assert (await cache.exists("none")).unwrap() is False
    assert (await cache.delete("none")).unwrap() is False


@pytest.mark.asyncio
async def test_bulk_delete_counts_none_once_and_ignores_expired(monkeypatch):
    from quadkit.cache.backends import memory_state

    now = [100.0]
    monkeypatch.setattr(memory_state.ambient_clock, "timestamp", lambda: now[0])
    cache = MemoryCacheBackend(CacheOperationConfig(default_ttl=None, key_prefix=""))
    await cache.set("none", None)
    await cache.set("old", "value", ttl=1)
    now[0] = 101.0
    assert (await cache.delete_many(["none", "none", "old"])).unwrap() == 1
    assert (await cache.get_many(["none", "old"])).unwrap() == {}
    await cache.set("expired", None, ttl=1)
    now[0] = 102.0
    assert (await cache.delete_pattern("*")).unwrap() == 0


@pytest.mark.asyncio
async def test_state_store_bulk_reports_stored_none():
    store = MemoryStateStore()
    await store.set("none", None)
    assert await store.get_bulk(["none", "missing"]) == {"none": None}


@pytest.mark.asyncio
async def test_delete_uses_actual_result_and_does_not_count_expired(monkeypatch):
    from quadkit.cache.backends import memory_state

    now = [100.0]
    monkeypatch.setattr(memory_state.ambient_clock, "timestamp", lambda: now[0])
    cache = MemoryCacheBackend(CacheOperationConfig(default_ttl=None, key_prefix=""))
    await cache.set("old", None, ttl=1)
    now[0] = 101.0
    assert (await cache.delete("old")).unwrap() is False
    assert (await cache.delete_many(["old"])).unwrap() == 0
    store = MemoryStateStore()
    await store.set("old", None, ttl=1)
    now[0] = 102.0
    assert await store.delete("old") is False


@pytest.mark.asyncio
async def test_cache_delete_uses_store_acknowledgement():
    from unittest.mock import AsyncMock

    cache = MemoryCacheBackend(CacheOperationConfig(default_ttl=None))
    cache._store.delete = AsyncMock(return_value=False)
    assert (await cache.delete("key")).unwrap() is False
    assert (await cache.delete_many(["key"])).unwrap() == 0
