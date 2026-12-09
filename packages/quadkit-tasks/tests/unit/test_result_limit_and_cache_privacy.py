"""Task result listing parity and cache exception privacy."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.contracts.infra.tasks import TaskQueueError
from quadkit.result import Err, Ok
from quadkit.tasks._cache_store import cache_call
from quadkit.tasks.models.job import JobResult
from quadkit.tasks.results import CacheBackendResultStore, InMemoryResultStore


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [True, False, 1.5, "2", float("nan"), [], {}])
@pytest.mark.parametrize("method", ["get_completed", "get_failed"])
async def test_bad_limits_rejected_before_cache_access(bad, method):
    """Malformed limits must fail identically without I/O."""
    cache = MagicMock()
    cache.get = AsyncMock(return_value=Ok(None))
    for store in (InMemoryResultStore(), CacheBackendResultStore(cache)):
        with pytest.raises(ValueError, match="limit"):
            await getattr(store, method)(bad)
    cache.get.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, -1, -100])
async def test_nonpositive_limit_never_accesses_cache(limit):
    """Preserve the existing empty-result behavior."""
    cache = MagicMock()
    cache.get = AsyncMock(return_value=Ok(None))
    for store in (InMemoryResultStore(), CacheBackendResultStore(cache)):
        assert await store.get_completed(limit) == []
        assert await store.get_failed(limit) == []
    cache.get.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["raised", "err", "bad"])
async def test_cache_failure_does_not_chain_sensitive_detail(kind):
    """Raw backend details must not survive in exception chains."""

    async def operation():
        if kind == "raised":
            raise RuntimeError("private cache credential")
        if kind == "err":
            return Err(RuntimeError("private cache credential"))
        return "private cache credential"

    with pytest.raises(TaskQueueError, match="outcome is unknown") as caught:
        await cache_call(operation())
    assert caught.value.__context__ is None
    assert caught.value.__cause__ is None
    assert "private" not in str(caught.value)


@pytest.mark.asyncio
async def test_cache_cancellation_is_not_swallowed():
    """Cancellation remains visible to the caller."""

    async def operation():
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await cache_call(operation())


@pytest.mark.asyncio
async def test_result_limit_ordering_memory_store():
    """Limits retain newest-first ordering."""
    store = InMemoryResultStore()
    await store.store("1", JobResult.ok("first"))
    await store.store("2", JobResult.ok("second"))
    await store.store("3", JobResult.fail("failure"))
    assert [r.data for r in await store.get_completed(1)] == ["second"]
    assert len(await store.get_completed()) == 2
    assert len(await store.get_failed(1)) == 1
