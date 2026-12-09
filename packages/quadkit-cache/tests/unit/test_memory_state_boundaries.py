"""Capacity and exact-deadline behavior for the in-memory state store."""

from __future__ import annotations

import pytest

from quadkit.cache.backends.memory.backend import MemoryCacheBackend
from quadkit.cache.backends.memory_state import MemoryStateStore


@pytest.mark.parametrize("capacity", [0, -1, True, False, 1.5, "1"])
@pytest.mark.parametrize("factory", [MemoryStateStore, MemoryCacheBackend])
def test_invalid_capacity_is_rejected_at_construction(factory, capacity):
    with pytest.raises(ValueError, match="max_size"):
        factory(max_size=capacity)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["get", "exists", "ttl", "expire"])
async def test_expiration_at_exact_deadline(monkeypatch, operation):
    now = [100.0]
    monkeypatch.setattr(
        "quadkit.cache.backends.memory_state.ambient_clock.timestamp", lambda: now[0]
    )
    store = MemoryStateStore(max_size=1)
    await store.set("key", "value", ttl=10)
    now[0] = 110.0
    result = (
        await getattr(store, operation)("key", 30)
        if operation == "expire"
        else await getattr(store, operation)("key")
    )
    if operation == "ttl":
        assert type(result) is int
        assert result == -2
    elif operation in ("exists", "expire"):
        assert result is False
    else:
        assert result is None
    assert "key" not in store._data


@pytest.mark.asyncio
async def test_capacity_reaps_entries_at_exact_deadline_before_lru(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(
        "quadkit.cache.backends.memory_state.ambient_clock.timestamp", lambda: now[0]
    )
    store = MemoryStateStore(max_size=2)
    await store.set("live", 1)
    await store.set("expires", 2, ttl=5)
    now[0] = 105.0
    await store.set("new", 3)
    assert await store.get("live") == 1
    assert await store.get("expires") is None
    assert await store.get("new") == 3
    assert store.eviction_count == 0


@pytest.mark.asyncio
async def test_zero_expire_is_rejected_without_mutation():
    store = MemoryStateStore()
    await store.set("key", "value")
    with pytest.raises(ValueError, match="ttl"):
        await store.expire("key", 0)
    assert await store.get("key") == "value"
