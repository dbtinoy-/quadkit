"""Failure and concurrency boundaries of task result and progress stores."""

from __future__ import annotations

import asyncio
import traceback
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.contracts.infra.tasks import TaskQueueError
from quadkit.result import Err, Ok
from quadkit.tasks.models.job import JobResult
from quadkit.tasks.progress.cache_backend import CacheBackendProgressStore
from quadkit.tasks.progress.core import (
    InMemoryProgressStore,
    ProgressInfo,
    ProgressTracker,
)
from quadkit.tasks.results.cache_backend import CacheBackendResultStore
from quadkit.tasks.results.core import InMemoryResultStore


@pytest.mark.parametrize("progress", [False, True])
@pytest.mark.parametrize(
    "reply", [None, False, Err(ValueError("PRIVATE_BACKEND_SENTINEL")), Ok(True)]
)
async def test_cache_write_rejects_failed_or_malformed_result(
    progress: bool, reply: Any
) -> None:
    """Only Ok(None) can acknowledge a result or progress write."""
    cache = MagicMock()
    cache.set = AsyncMock(return_value=reply)
    store: Any = (
        CacheBackendProgressStore(cache) if progress else CacheBackendResultStore(cache)
    )
    operation = (
        store.save(ProgressInfo(job_id="private-id"))
        if progress
        else store.store("private-id", JobResult.ok())
    )
    with pytest.raises(TaskQueueError, match="outcome is unknown") as caught:
        await operation
    assert "PRIVATE_BACKEND_SENTINEL" not in "".join(
        traceback.format_exception(caught.value)
    )


@pytest.mark.parametrize("progress", [False, True])
async def test_cache_failure_is_not_misreported_as_miss(progress: bool) -> None:
    """Err and exceptions on reads raise sanitized errors rather than returning None."""
    cache = MagicMock()
    store: Any = (
        CacheBackendProgressStore(cache) if progress else CacheBackendResultStore(cache)
    )
    for reply in [Err(ValueError("PRIVATE_READ_SENTINEL")), None, "unwrapped"]:
        cache.get = AsyncMock(return_value=reply)
        with pytest.raises(TaskQueueError, match="outcome is unknown") as caught:
            await store.get("id")
        assert "PRIVATE_READ_SENTINEL" not in "".join(
            traceback.format_exception(caught.value)
        )
    cache.get = AsyncMock(side_effect=ConnectionError("PRIVATE_READ_SENTINEL"))
    with pytest.raises(TaskQueueError, match="outcome is unknown") as caught:
        await store.get("id")
    assert "PRIVATE_READ_SENTINEL" not in "".join(
        traceback.format_exception(caught.value)
    )
    cache.get = AsyncMock(return_value=Ok(None))
    assert await store.get("id") is None


@pytest.mark.parametrize("progress", [False, True])
@pytest.mark.parametrize("reply", [Err(ValueError("private")), Ok(None), Ok(1), True])
async def test_cache_delete_requires_boolean_result(progress: bool, reply: Any) -> None:
    """Deletion only accepts a wrapped boolean acknowledgement."""
    cache = MagicMock()
    cache.delete = AsyncMock(return_value=reply)
    store: Any = (
        CacheBackendProgressStore(cache) if progress else CacheBackendResultStore(cache)
    )
    with pytest.raises(TaskQueueError, match="outcome is unknown"):
        await store.delete("id")


async def test_corrupt_index_is_not_overwritten_and_index_id_is_reserved() -> None:
    """Index corruption and reserved IDs do not look like a clean write."""
    cache = MagicMock()
    cache.set = AsyncMock(return_value=Ok(None))
    cache.get = AsyncMock(return_value=Ok('{"not":"an index"}'))
    store = CacheBackendResultStore(cache)
    with pytest.raises(TaskQueueError, match="Invalid task result index"):
        await store.store("id", JobResult.ok())
    assert cache.set.await_count == 1  # record may already exist
    with pytest.raises(ValueError, match="Reserved"):
        await store.store("__index__", JobResult.ok())
    assert cache.set.await_count == 1


async def test_cache_index_write_failure_is_not_reported_as_success() -> None:
    """A successful record write followed by failed indexing has an unknown outcome."""
    cache = MagicMock()
    cache.set = AsyncMock(side_effect=[Ok(None), Err(ValueError("private"))])
    cache.get = AsyncMock(return_value=Ok(None))
    store = CacheBackendResultStore(cache)
    with pytest.raises(TaskQueueError, match="outcome is unknown"):
        await store.store("id", JobResult.ok())
    assert cache.set.await_count == 2


async def test_progress_corruption_and_unsupported_listing() -> None:
    """Corrupt or misidentified records do not masquerade as absent or active data."""
    cache = MagicMock()
    store = CacheBackendProgressStore(cache)
    for raw in ("bad-json", "[]", '{"job_id":"other"}'):
        cache.get = AsyncMock(return_value=Ok(raw))
        with pytest.raises(TaskQueueError, match="Invalid task progress data"):
            await store.get("id")
    with pytest.raises(NotImplementedError, match="enumeration"):
        await store.list_active()


async def test_memory_waiters_survive_other_waiter_timeout_and_cancellation() -> None:
    """One waiter ending does not detach the event used by another waiter."""
    store = InMemoryResultStore()
    timed = asyncio.create_task(store.wait("id", timeout=0.02))
    cancelled = asyncio.create_task(store.wait("id", timeout=5))
    survivor = asyncio.create_task(store.wait("id", timeout=5))
    assert await timed is None
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    assert store.get_stats()["pending_waiters"] == 1
    await store.store("id", JobResult.ok(data="done"))
    received = await asyncio.wait_for(survivor, 1)
    assert received is not None
    assert received.data == "done"
    assert store.get_stats()["pending_waiters"] == 0


async def test_memory_waiter_cancellation_cleans_up() -> None:
    """Cancelled last waiters do not leak pending metadata."""
    store = InMemoryResultStore()
    task = asyncio.create_task(store.wait("id", timeout=5))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert store.get_stats()["pending_waiters"] == 0


async def test_memory_result_replacement_at_capacity_preserves_other_record() -> None:
    """Overwriting an existing ID does not evict an unrelated result."""
    store = InMemoryResultStore(max_size=2)
    await store.store("a", JobResult.ok(1))
    await store.store("b", JobResult.ok(2))
    await store.store("a", JobResult.ok(3))
    assert (await store.get("a")).data == 3
    assert (await store.get("b")).data == 2
    assert [item.data for item in await store.get_completed()] == [3, 2]
    await store.store("c", JobResult.ok(4))
    assert await store.get("b") is None
    assert (await store.get("a")).data == 3


async def test_memory_progress_snapshots_are_detached() -> None:
    """Progress snapshots cannot mutate stored state through nested metadata."""
    store = InMemoryProgressStore()
    tracker = ProgressTracker("id", store)
    metadata = {"items": [1]}
    await tracker.update(1, 2, nested=metadata)
    metadata["items"].append(2)
    snapshot = tracker.info
    snapshot.metadata["nested"]["items"].append(3)
    saved = await store.get("id")
    assert saved is not None
    assert saved.metadata == {"nested": {"items": [1]}}
    saved.metadata["nested"]["items"].append(4)
    assert (await store.list_active())[0].metadata == {"nested": {"items": [1]}}
    await tracker.update(2, 3)
    assert (await store.get("id")).metadata == {"nested": {"items": [1]}}
