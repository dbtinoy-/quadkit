"""Content checkpoint cache must distinguish misses from failures."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from quadkit.cache.backends.memory.backend import MemoryCacheBackend
from quadkit.cache.config import CacheOperationConfig
from quadkit.contracts.workflow.content_checkpoint import (
    ContentCheckpointEntry,
    ContentCheckpointKey,
)
from quadkit.result import Err, Ok
from quadkit.workflow.checkpoint import (
    CacheContentCheckpointStore,
    ContentCheckpointCacheError,
)


def key():
    return ContentCheckpointKey("stage", "tenant", b"a" * 32, b"b" * 32)


def entry():
    return ContentCheckpointEntry({"value": 3}, None, datetime.now(UTC), "v1", 10)


@pytest.mark.asyncio
async def test_real_memory_cache_round_trip_and_evict():
    cache = MemoryCacheBackend(CacheOperationConfig(default_ttl=None, key_prefix=""))
    store = CacheContentCheckpointStore(cache, default_ttl=None)
    await store.set(key(), entry())
    actual = await store.get(key())
    assert actual is not None
    assert actual.output == {"value": 3}
    assert actual.stage_handler_version == "v1"
    await store.evict(key())
    await store.evict(key())  # an already missing item is valid
    assert await store.get(key()) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["get", "set", "evict"])
@pytest.mark.parametrize("response", [Err(ValueError("private")), None, True, object()])
async def test_failed_or_malformed_backend_result_is_not_success_or_miss(
    operation, response
):
    backend = SimpleNamespace(
        get=AsyncMock(return_value=response),
        set=AsyncMock(return_value=response),
        delete=AsyncMock(return_value=response),
    )
    store = CacheContentCheckpointStore(backend)
    call = (
        store.get(key())
        if operation == "get"
        else store.set(key(), entry())
        if operation == "set"
        else store.evict(key())
    )
    with pytest.raises(ContentCheckpointCacheError) as caught:
        await call
    assert "private" not in str(caught.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operation", "response"),
    [("set", Ok(True)), ("evict", Ok(1)), ("evict", Ok(None))],
)
async def test_invalid_success_payload_is_rejected(operation, response):
    backend = SimpleNamespace(
        set=AsyncMock(return_value=response), delete=AsyncMock(return_value=response)
    )
    store = CacheContentCheckpointStore(backend)
    call = store.set(key(), entry()) if operation == "set" else store.evict(key())
    with pytest.raises(ContentCheckpointCacheError, match="acknowledgement"):
        await call


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload", ["not json", "[]", "{}", {"wrong": "type"}, '{"completed_at":"bad"}']
)
async def test_corrupt_checkpoint_is_not_a_cache_miss(payload):
    store = CacheContentCheckpointStore(
        SimpleNamespace(get=AsyncMock(return_value=Ok(payload)))
    )
    with pytest.raises(ContentCheckpointCacheError, match="Invalid cached checkpoint"):
        await store.get(key())


@pytest.mark.asyncio
async def test_backend_cancellation_propagates():
    store = CacheContentCheckpointStore(
        SimpleNamespace(get=AsyncMock(side_effect=asyncio.CancelledError()))
    )
    with pytest.raises(asyncio.CancelledError):
        await store.get(key())


@pytest.mark.asyncio
async def test_backend_exception_is_redacted():
    store = CacheContentCheckpointStore(
        SimpleNamespace(get=AsyncMock(side_effect=RuntimeError("private content")))
    )
    with pytest.raises(ContentCheckpointCacheError) as caught:
        await store.get(key())
    assert "private content" not in str(caught.value)
    assert caught.value.__cause__ is None


@pytest.mark.asyncio
async def test_failure_after_real_cache_write_has_unknown_outcome():
    cache = MemoryCacheBackend(CacheOperationConfig(default_ttl=None, key_prefix=""))
    store = CacheContentCheckpointStore(cache, default_ttl=None)
    real_set = cache.set

    async def lost_result(*args, **kwargs):
        assert (await real_set(*args, **kwargs)).is_ok()
        return Ok(True)

    cache.set = lost_result
    with pytest.raises(ContentCheckpointCacheError, match="acknowledgement"):
        await store.set(key(), entry())
    assert (await store.get(key())).output == {"value": 3}
