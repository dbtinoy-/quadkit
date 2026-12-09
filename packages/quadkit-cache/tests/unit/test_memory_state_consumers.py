"""Memory state and storage acknowledge their own distinct protocols."""

import pytest

from quadkit.cache.backends.memory.kv import InMemoryStorage
from quadkit.cache.backends.memory_state import MemoryStateStore


@pytest.mark.asyncio
async def test_memory_state_set_acknowledges_contract():
    state = MemoryStateStore()
    assert await state.set("ordinary", {"a": 1}) is None
    assert await state.get("ordinary") == {"a": 1}


@pytest.mark.asyncio
async def test_memory_kv_boolean_set_and_stored_null_existence():
    store = InMemoryStorage()
    assert await store.set("key", None, namespace="a") is True
    assert await store.get("key", "a") is None
    assert await store.exists("key", "a") is True
    assert await store.exists("key", "b") is False
    assert await store.delete("key", "a") is True
    assert await store.exists("key", "a") is False
