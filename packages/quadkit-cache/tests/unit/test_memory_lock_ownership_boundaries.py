"""Memory lock expiry and owner-checked protocol behavior."""

import asyncio

import pytest

from quadkit.cache.backends.memory_lock import MemoryLockStore


@pytest.mark.asyncio
async def test_extend_and_release_respect_owner_and_expiry(monkeypatch):
    clock = [10.0]
    monkeypatch.setattr(
        "quadkit.cache.backends.memory_lock.ambient_clock.monotonic", lambda: clock[0]
    )
    store = MemoryLockStore()
    assert await store.acquire("key", "first", 5)
    assert not await store.extend("key", "other", 20)
    assert not await store.release("key", "other")
    clock[0] = 14
    assert await store.extend("key", "first", 10)
    clock[0] = 15
    assert await store.is_locked("key")
    clock[0] = 24
    assert not await store.extend("key", "first", 10)
    assert not await store.release("key", "first")
    assert await store.acquire("key", "second", 5)
    assert not await store.release("key", "first")
    assert await store.release("key", "second")


@pytest.mark.asyncio
@pytest.mark.parametrize("ttl", [0, -1, True, 1.5, None])
async def test_invalid_ttl_cannot_replace_or_extend_existing_lock(ttl):
    store = MemoryLockStore()
    assert await store.acquire("key", "owner", 60)
    with pytest.raises(ValueError, match="positive integer"):
        await store.acquire("key", "owner", ttl)
    with pytest.raises(ValueError, match="positive integer"):
        await store.extend("key", "owner", ttl)
    assert await store.is_locked("key")


@pytest.mark.asyncio
async def test_concurrent_acquire_has_one_winner():
    store = MemoryLockStore()
    outcomes = await asyncio.gather(
        *(store.acquire("key", str(i), 30) for i in range(50))
    )
    assert outcomes.count(True) == 1
    assert outcomes.count(False) == 49
