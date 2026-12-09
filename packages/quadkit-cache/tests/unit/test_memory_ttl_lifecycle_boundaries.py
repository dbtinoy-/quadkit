"""Memory TTL and cleanup lifecycle boundaries."""

import asyncio

import pytest

from quadkit.cache.backends.memory.backend import MemoryCacheBackend
from quadkit.cache.backends.memory.kv import InMemoryStorage
from quadkit.cache.backends.memory_state import MemoryStateStore
from quadkit.cache.config import CacheOperationConfig

INVALID = [0, -1, True, False, 1.5, "1", 2_147_483_648]


@pytest.mark.asyncio
@pytest.mark.parametrize("ttl", INVALID)
async def test_invalid_ttl_cannot_overwrite_or_expire_state(ttl):
    store = MemoryStateStore(max_size=1)
    await store.set("key", "old", 30)
    before = store._data.copy()
    with pytest.raises(ValueError, match="ttl"):
        await store.set("other", "new", ttl)
    with pytest.raises(ValueError, match="ttl"):
        await store.set_many({}, ttl)
    with pytest.raises(ValueError, match="ttl"):
        await store.expire("key", ttl)
    with pytest.raises(ValueError, match="ttl"):
        await store.expire("missing", ttl)
    assert store._data == before
    assert await store.get("key") == "old"
    assert store.eviction_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("ttl", INVALID)
async def test_memory_cache_reports_invalid_ttl_not_silent_default(ttl):
    backend = MemoryCacheBackend(config=CacheOperationConfig(default_ttl=30))
    assert (await backend.set("key", "old")).is_ok()
    assert (await backend.set("key", "new", ttl)).is_err()
    assert (await backend.set_many({}, ttl)).is_err()
    assert (await backend.get("key")).unwrap() == "old"


@pytest.mark.asyncio
@pytest.mark.parametrize("ttl", INVALID)
async def test_memory_storage_invalid_ttl_does_not_create_namespace(ttl):
    store = InMemoryStorage(default_ttl=30)
    with pytest.raises(ValueError, match="ttl"):
        await store.set("key", "new", namespace="new", ttl=ttl)
    assert store.get_stats()["namespaces"] == {}


@pytest.mark.parametrize("ttl", INVALID)
def test_invalid_memory_storage_default_fails_early(ttl):
    with pytest.raises(ValueError, match="ttl"):
        InMemoryStorage(default_ttl=ttl)


@pytest.mark.parametrize(
    "value", [0, -1, True, "1", float("nan"), float("inf"), 10**500]
)
def test_invalid_cleanup_interval_fails_early(value):
    with pytest.raises(ValueError, match="cleanup_interval"):
        InMemoryStorage(cleanup_interval=value)


@pytest.mark.asyncio
async def test_repeated_connect_does_not_leak_cleanup_task():
    store = InMemoryStorage()
    await store.connect()
    task = store._cleanup_task
    await store.connect()
    assert store._cleanup_task is task
    await store.disconnect()
    assert task.done()
    assert not store._connected
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_connect_waits_for_inflight_disconnect_before_restarting():
    store = InMemoryStorage()
    entered, release = asyncio.Event(), asyncio.Event()

    async def cleanup():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            entered.set()
            await release.wait()

    store._periodic_cleanup = cleanup
    await store.connect()
    await asyncio.sleep(0)
    old_task = store._cleanup_task
    disconnecting = asyncio.create_task(store.disconnect())
    await asyncio.wait_for(entered.wait(), 1)
    reconnecting = asyncio.create_task(store.connect())
    await asyncio.sleep(0)
    assert not reconnecting.done()
    release.set()
    await asyncio.wait_for(asyncio.gather(disconnecting, reconnecting), 1)
    assert old_task.done()
    assert store._connected
    assert store._cleanup_task is not old_task
    await store.disconnect()


@pytest.mark.asyncio
async def test_disconnect_does_not_swallow_cancellation_of_its_caller():
    store = InMemoryStorage()
    entered = asyncio.Event()

    async def cleanup():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            entered.set()
            await asyncio.Event().wait()

    store._periodic_cleanup = cleanup
    await store.set("key", "value")
    await store.connect()
    await asyncio.sleep(0)
    disconnecting = asyncio.create_task(store.disconnect())
    await asyncio.wait_for(entered.wait(), 1)
    disconnecting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await disconnecting
    assert not store._connected
    assert await store.get("key") == "value"
    await store.disconnect()
    assert await store.get("key") is None
