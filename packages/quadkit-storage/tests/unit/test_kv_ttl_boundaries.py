"""Invalid TTLs must not turn expiring entries into permanent values."""

import pytest

from quadkit.storage.kv.local import LocalStorage
from quadkit.storage.kv.memory import InMemoryKVStorage


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["memory", "local"])
@pytest.mark.parametrize(
    "ttl", [0, -1, True, False, 1.2, float("nan"), float("inf"), "1", 2**31]
)
async def test_invalid_ttl_does_not_mutate_previous_entry(tmp_path, backend, ttl):
    store = InMemoryKVStorage() if backend == "memory" else LocalStorage(tmp_path)
    assert await store.set("key", "original", ttl=60)
    with pytest.raises(ValueError, match="ttl"):
        await store.set("key", "changed", ttl=ttl)
    assert await store.get("key") == "original"


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["memory", "local"])
async def test_none_ttl_removes_expiry_on_overwrite(tmp_path, backend):
    store = InMemoryKVStorage() if backend == "memory" else LocalStorage(tmp_path)
    assert await store.set("key", "old", ttl=60)
    assert await store.set("key", "new", ttl=None)
    assert await store.get("key") == "new"
