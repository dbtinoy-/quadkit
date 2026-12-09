"""Cross-owner isolation tests for CacheMemoryBackend.

Uses a test-local fake CacheBackendProtocol that records every key
access so tests can assert keys are namespaced by owner and that one
owner's operations never touch another's keys.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

from helpers import make_entry
import pytest

from quadkit.ai.memory.backends.cache import CacheMemoryBackend
from quadkit.ai.memory.exceptions import MemoryStoreError
from quadkit.contracts.ai.memory import MemoryEntry, MemoryQuery
from quadkit.result import Err, Ok


class _FakeCache:
    def __init__(self) -> None:
        self._data: dict[str, str] = {}
        self.accessed: list[str] = []

    async def get(self, key: str) -> Any:
        self.accessed.append(key)
        return Ok(self._data.get(key))

    async def set(self, key: str, value: str, ttl: int | None = None) -> Any:
        self._data[key] = value
        return Ok(None)

    async def delete(self, key: str) -> Any:
        self._data.pop(key, None)
        return Ok(None)

    async def health_check(self, timeout: float = 5.0) -> Any:
        return Ok(None)


class TestCacheMemoryBackendOwnerIsolation:
    def setup_method(self) -> None:
        self.cache = _FakeCache()
        self.backend = CacheMemoryBackend(self.cache)

    @pytest.mark.asyncio
    async def test_keys_are_namespaced_by_owner(self) -> None:
        await self.backend.store(make_entry("a1", owner_id="A"))
        await self.backend.store(make_entry("b1", owner_id="B"))

        memory_keys = [k for k in self.cache._data if k.startswith("mem:A:")]
        assert len(memory_keys) == 1
        assert any(k.startswith("mem:B:") for k in self.cache._data)
        assert "mem:index:A" in self.cache._data
        assert "mem:index:B" in self.cache._data

    @pytest.mark.asyncio
    async def test_retrieve_scoped_to_owner(self) -> None:
        await self.backend.store(make_entry("a1", owner_id="A"))
        await self.backend.store(make_entry("b1", owner_id="B"))

        results = await self.backend.retrieve(MemoryQuery(owner_id="B", query="x"))

        assert len(results) == 1
        assert results[0].entry.owner_id == "B"

    @pytest.mark.asyncio
    async def test_get_recent_scoped_to_owner(self) -> None:
        await self.backend.store(make_entry("a1", owner_id="A"))
        await self.backend.store(make_entry("b1", owner_id="B"))

        recent = await self.backend.get_recent(10, "A")

        assert [e.owner_id for e in recent] == ["A"]

    @pytest.mark.asyncio
    async def test_delete_scoped_to_owner(self) -> None:
        a_entry = make_entry("a1", owner_id="A")
        await self.backend.store(a_entry)
        await self.backend.store(make_entry("b1", owner_id="B"))

        await self.backend.delete(a_entry.id, "A")

        assert len(await self.backend.get_recent(10, "A")) == 0
        assert len(await self.backend.get_recent(10, "B")) == 1

    @pytest.mark.asyncio
    async def test_clear_touches_only_owner_keys(self) -> None:
        await self.backend.store(make_entry("a1", owner_id="A"))
        await self.backend.store(make_entry("b1", owner_id="B"))
        accessed_before = set(self.cache.accessed)

        await self.backend.clear("A")

        accessed_during = set(self.cache.accessed) - accessed_before
        assert not any("mem:B" in key for key in accessed_during)
        assert len(await self.backend.get_recent(10, "A")) == 0
        assert len(await self.backend.get_recent(10, "B")) == 1

    @pytest.mark.parametrize("operation", ["get", "set", "delete"])
    @pytest.mark.asyncio
    async def test_cache_errors_omit_private_keys_and_backend_text(
        self,
        operation: str,
    ) -> None:
        secret = "backend failed at /srv/private/cache-node-4"
        cache = _FakeCache()
        backend = CacheMemoryBackend(cache)
        key = "mem:PRIVATE_OWNER_ID:PRIVATE_MEMORY_ENTRY_ID"
        failure = Err(RuntimeError(secret))

        cache.get = AsyncMock(return_value=failure)
        cache.set = AsyncMock(return_value=failure)
        cache.delete = AsyncMock(return_value=failure)

        calls = {
            "get": lambda: backend._cache_get_text(key),
            "set": lambda: backend._cache_set_text(key, "{}"),
            "delete": lambda: backend._cache_delete(key),
        }
        with pytest.raises(MemoryStoreError) as raised:
            await calls[operation]()

        assert "RuntimeError" in str(raised.value)
        assert key not in str(raised.value)
        assert "PRIVATE_OWNER_ID" not in str(raised.value)
        assert "PRIVATE_MEMORY_ENTRY_ID" not in str(raised.value)
        assert secret not in str(raised.value)
        assert raised.value.__cause__ is None


async def _operate(
    backend: CacheMemoryBackend, operation: str, entry: MemoryEntry
) -> None:
    if operation == "store":
        await backend.store(entry)
    elif operation == "retrieve":
        await backend.retrieve(MemoryQuery(owner_id=entry.owner_id, query=""))
    elif operation == "recent":
        await backend.get_recent(10, entry.owner_id)
    elif operation == "delete":
        await backend.delete(entry.id, entry.owner_id)
    elif operation == "clear":
        await backend.clear(entry.owner_id)
    else:
        raise AssertionError("Unknown test operation")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("owner", "entry_id", "operation"),
    [
        (owner, entry_id, op)
        for owner, entry_id in [("a:b", "c"), ("index", "victim")]
        for op in ("store", "retrieve", "recent", "delete", "clear")
    ]
    + [("a", "b:c", op) for op in ("store", "delete")],
)
async def test_ambiguous_identifiers_refused_before_cache_access(
    owner, entry_id, operation
):
    from dataclasses import replace

    cache = _FakeCache()
    backend = CacheMemoryBackend(cache)
    entry = replace(make_entry(owner_id=owner), id=entry_id)
    with pytest.raises(MemoryStoreError):
        await _operate(backend, operation, entry)
    assert cache._data == {}
    assert cache.accessed == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation", ["store", "retrieve", "recent", "delete", "clear"]
)
async def test_corrupt_index_blocks_operation_without_mutation(operation):
    from dataclasses import replace

    cache = _FakeCache()
    backend = CacheMemoryBackend(cache)
    entry = replace(make_entry(owner_id="alice"), id="one")
    cache._data["mem:index:alice"] = '["one", "foreign:id"]'
    cache._data["mem:alice:one"] = backend._to_json(entry)
    before = cache._data.copy()
    with pytest.raises(MemoryStoreError):
        await _operate(backend, operation, entry)
    assert cache._data == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation", ["store", "retrieve", "recent", "delete", "clear"]
)
async def test_mismatched_stored_identity_refused_without_mutation(operation):
    from dataclasses import replace

    cache = _FakeCache()
    backend = CacheMemoryBackend(cache)
    intended = replace(make_entry(owner_id="alice"), id="one")
    foreign = replace(intended, owner_id="bob", content="private-sentinel")
    cache._data["mem:index:alice"] = '["one"]'
    cache._data["mem:alice:one"] = backend._to_json(foreign)
    before = cache._data.copy()
    with pytest.raises(MemoryStoreError) as exc:
        await _operate(backend, operation, intended)
    assert cache._data == before
    assert "private-sentinel" not in str(exc.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw", ["{}", "[123]", '["safe", "unsafe:id"]', "", "not json"]
)
async def test_invalid_index_fails_closed(raw):
    cache = _FakeCache()
    cache._data["mem:index:alice"] = raw
    backend = CacheMemoryBackend(cache)
    before = cache._data.copy()
    with pytest.raises(MemoryStoreError):
        await backend.clear("alice")
    assert cache._data == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "identity",
    [
        {"owner_id": "alice", "id": "other"},
        {"owner_id": "bob", "id": "one"},
        {"id": "one"},
    ],
)
async def test_stored_identity_must_match_exactly(identity):
    from quadkit.serialization.backends.json import dumps_str

    cache = _FakeCache()
    cache._data["mem:index:alice"] = '["one"]'
    cache._data["mem:alice:one"] = dumps_str(identity)
    backend = CacheMemoryBackend(cache)
    with pytest.raises(MemoryStoreError, match="identity"):
        await backend.get_recent(10, "alice")


@pytest.mark.asyncio
async def test_legacy_safe_keys_remain_readable_and_writable():
    from dataclasses import replace

    cache = _FakeCache()
    backend = CacheMemoryBackend(cache)
    entry = replace(make_entry(owner_id="안나"), id="é")
    cache._data["mem:index:안나"] = '["é"]'
    cache._data["mem:안나:é"] = backend._to_json(entry)
    assert await backend.get_recent(1, "안나") == [entry]
    await backend.store(replace(entry, content="updated"))
    assert (await backend.get_recent(1, "안나"))[0].content == "updated"
    await backend.delete("é", "안나")
    assert await backend.get_recent(1, "안나") == []


@pytest.mark.asyncio
async def test_clear_validates_every_observed_entry_before_deleting():
    from dataclasses import replace

    cache = _FakeCache()
    backend = CacheMemoryBackend(cache)
    first = replace(make_entry(owner_id="alice"), id="one")
    second = replace(first, id="two", owner_id="bob")
    cache._data["mem:index:alice"] = '["one", "two"]'
    cache._data["mem:alice:one"] = backend._to_json(first)
    cache._data["mem:alice:two"] = backend._to_json(second)
    before = cache._data.copy()
    with pytest.raises(MemoryStoreError, match="identity"):
        await backend.clear("alice")
    assert cache._data == before


def test_allowed_keys_and_index_namespaces_do_not_collide():
    cache = _FakeCache()
    backend = CacheMemoryBackend(cache)
    components = ["", "a", "index", "index2", "é", "安娜", "-_"]
    owners = [value for value in components if value != "index"]
    keys = [backend._key(owner, entry) for owner in owners for entry in components]
    indices = [backend._index_key(owner) for owner in owners]
    assert len(keys) == len(set(keys))
    assert len(indices) == len(set(indices))
    assert set(keys).isdisjoint(indices)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw", ['{"owner_id":"alice","id":"one"}', "not-json", b"\xff"]
)
async def test_invalid_entry_does_not_mutate_or_expose_data(raw):
    cache = _FakeCache()
    backend = CacheMemoryBackend(cache)
    cache._data["mem:index:alice"] = '["one"]'
    cache._data["mem:alice:one"] = raw
    before = cache._data.copy()
    with pytest.raises(MemoryStoreError) as exc:
        await backend.delete("one", "alice")
    assert cache._data == before
    assert "not-json" not in str(exc.value)
    assert exc.value.__cause__ is None
