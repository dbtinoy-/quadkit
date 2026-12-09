"""Expiry-aware deletes preserve namespace and None semantics."""

import pytest

from quadkit.storage.kv import memory
from quadkit.storage.kv.memory import InMemoryKVStorage


@pytest.mark.asyncio
async def test_delete_expired_is_absent_and_does_not_delete_other_namespace(
    monkeypatch,
):
    clock = [100.0]
    monkeypatch.setattr(memory.ambient_clock, "monotonic", lambda: clock[0])
    store = InMemoryKVStorage()
    await store.set("key", None, "tenant-a", ttl=1)
    await store.set("key", None, "tenant-b")
    clock[0] = 101.0
    assert await store.delete("key", "tenant-a") is False
    assert await store.exists("key", "tenant-a") is False
    assert await store.exists("key", "tenant-b") is True
    assert await store.delete("key", "tenant-b") is True
    assert await store.delete("key", "tenant-b") is False


@pytest.mark.asyncio
async def test_clock_failure_does_not_remove_entry(monkeypatch):
    store = InMemoryKVStorage()
    await store.set("key", "value", ttl=60)

    def broken_clock():
        raise RuntimeError("clock failure")

    with monkeypatch.context() as patch:
        patch.setattr(memory.ambient_clock, "monotonic", broken_clock)
        with pytest.raises(RuntimeError, match="clock failure"):
            await store.delete("key")
    assert await store.get("key") == "value"
