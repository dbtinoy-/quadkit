"""Result status, expiry and polling inputs cannot silently change outcomes."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.contracts.infra.tasks import TaskQueueError
from quadkit.result import Ok
from quadkit.tasks.models.job import JobResult
from quadkit.tasks.progress.cache_backend import CacheBackendProgressStore
from quadkit.tasks.results.cache_backend import CacheBackendResultStore
from quadkit.tasks.results.core import InMemoryResultStore


@pytest.mark.parametrize(
    "ttl", [0, -1, True, False, 1.5, "1", None, 2_147_483_648, 10**500]
)
def test_invalid_ttl_rejected_at_construction(ttl):
    """All three stores reject TTLs before touching the cache."""
    cache = MagicMock()
    for factory in (
        lambda: InMemoryResultStore(ttl=ttl),
        lambda: CacheBackendResultStore(cache, ttl=ttl),
        lambda: CacheBackendProgressStore(cache, ttl=ttl),
    ):
        with pytest.raises(ValueError, match="ttl"):
            factory()
    assert not cache.mock_calls


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["false", 1, 0, None, [], {}])
async def test_invalid_result_success_never_becomes_success(invalid):
    """Truthiness must not convert a malformed result into a successful job."""
    memory = InMemoryResultStore()
    await memory.store("id", JobResult.ok("old"))
    with pytest.raises(TaskQueueError, match="Invalid task result data"):
        await memory.store("id", JobResult(success=invalid, data="new"))
    assert (await memory.get("id")).data == "old"
    cache = MagicMock()
    cache.set = AsyncMock(return_value=Ok(None))
    cache.get = AsyncMock(return_value=Ok(None))
    backed = CacheBackendResultStore(cache)
    with pytest.raises(TaskQueueError, match="Invalid task result data"):
        await backed.store("id", JobResult(success=invalid))
    cache.set.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw", ['{"success":"false"}', '{"success":1}', '{"success":null}', "{}", "[]"]
)
async def test_cache_rejects_corrupt_status_without_fabricating_success(raw):
    """Corrupt cache payloads fail closed for both reads and listings."""
    cache = MagicMock()
    cache.get = AsyncMock(return_value=Ok(raw))
    store = CacheBackendResultStore(cache)
    with pytest.raises(TaskQueueError, match="Invalid task result data"):
        await store.get("id")
    cache.get.side_effect = [Ok('["id"]'), Ok(raw)]
    with pytest.raises(TaskQueueError, match="Invalid task result data"):
        await store.get_completed()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("timeout", "interval"),
    [
        (-1, 1),
        (True, 1),
        (float("inf"), 1),
        (10**500, 1),
        (1, 0),
        (1, -1),
        (1, True),
        (1, float("nan")),
    ],
)
async def test_invalid_wait_does_not_query_or_register_waiter(timeout, interval):
    """Invalid polling and deadlines fail before I/O and waiter allocation."""
    cache = MagicMock()
    cache.get = AsyncMock(return_value=Ok(None))
    memory, backed = InMemoryResultStore(), CacheBackendResultStore(cache)
    for store in (memory, backed):
        with pytest.raises(ValueError, match=r"timeout|poll_interval"):
            await store.wait("id", timeout=timeout, poll_interval=interval)
    cache.get.assert_not_awaited()
    assert memory.get_stats()["pending_waiters"] == 0


@pytest.mark.asyncio
async def test_exact_expiry_is_absent_for_read_list_and_delete(monkeypatch):
    """Expiry is inclusive, consistently across reads, listings and deletes."""
    now = [100.0]
    monkeypatch.setattr("quadkit.tasks.results.core.time.monotonic", lambda: now[0])
    store = InMemoryResultStore(ttl=5)
    await store.store("a", JobResult.ok())
    await store.store("b", JobResult.fail("failed"))
    await store.store("c", JobResult.ok())
    now[0] = 105.0
    assert await store.get_completed() == []
    assert await store.get_failed() == []
    assert await store.get("a") is None
    assert await store.delete("b") is False
    assert await store.cleanup_expired() == 1


@pytest.mark.asyncio
async def test_zero_timeout_still_checks_existing_result_once():
    """An immediate read succeeds without registering a waiter or polling."""
    store = InMemoryResultStore()
    await store.store("id", JobResult.ok(7))
    assert (await store.wait("id", timeout=0)).data == 7
    assert await store.wait("missing", timeout=0) is None


@pytest.mark.parametrize(
    "interval", [0, -1, True, "1", float("inf"), float("nan"), 10**500]
)
def test_invalid_default_poll_interval_rejected(interval):
    """The cache result store fails before creating a poll loop."""
    cache = MagicMock()
    with pytest.raises(ValueError, match="poll_interval"):
        CacheBackendResultStore(cache, poll_interval=interval)
    assert not cache.mock_calls
