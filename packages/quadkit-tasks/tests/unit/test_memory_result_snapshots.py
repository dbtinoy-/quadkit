"""In-memory task result snapshot and copy-failure boundaries."""

from __future__ import annotations

import asyncio
import traceback
from typing import Any

import pytest

from quadkit.contracts.infra.tasks import TaskQueueError
from quadkit.tasks.backends.memory import MemoryTaskQueue
from quadkit.tasks.dlq.core import DeadLetterQueue
from quadkit.tasks.execution.worker import TaskWorker, TaskWorkerServices
from quadkit.tasks.models.job import JobProtocol, JobResult
from quadkit.tasks.results.core import InMemoryResultStore


class CopyFailure:
    """A result value with a failing copy hook."""

    def __deepcopy__(self, memo: dict[int, Any]) -> Any:
        """Simulate a sensitive copy error."""
        raise RuntimeError("PRIVATE_COPY_ERROR")


class SelfCopyResult(JobResult):
    """An invalid top-level snapshot."""

    def __deepcopy__(self, memo: dict[int, Any]) -> JobResult:
        """Return the same result intentionally."""
        return self


class CopyOnce:
    """A value whose first copy becomes uncopyable."""

    def __deepcopy__(self, memo: dict[int, Any]) -> Any:
        """Return a value with a failing copy hook."""
        return CopyFailure()


async def test_read_copy_failure_propagates_without_removing_entry() -> None:
    """Read failures do not remove the stored entry."""
    store = InMemoryResultStore()
    await store.store("id", JobResult.ok(CopyOnce()))
    for operation in (store.get("id"), store.wait("id"), store.get_completed()):
        with pytest.raises(TaskQueueError, match="Unable to snapshot task result"):
            await operation
    assert store.get_stats()["stored"] == 1
    assert await store.get_completed(limit=0) == []
    assert await store.delete("id") is True


async def test_result_write_read_and_listing_are_independent_snapshots() -> None:
    """Input, individual reads and lists do not share ordinary nested state."""
    store = InMemoryResultStore()
    source = JobResult.ok({"items": [{"count": 1}]})
    source.id = "one"
    await store.store("one", source)
    source.success = False
    source.id = "changed"
    source.data["items"][0]["count"] = 2

    first = await store.get("one")
    assert first is not None
    assert first.success is True
    assert first.id == "one"
    assert first.data == {"items": [{"count": 1}]}
    first.success = False
    first.data["items"][0]["count"] = 3

    listed = await store.get_completed()
    assert len(listed) == 1
    listed[0].data["items"].append({"count": 4})
    assert await store.get_failed() == []
    again = await store.get("one")
    assert again is not None
    assert again.success is True
    assert again.data == {"items": [{"count": 1}]}

    failed = JobResult(success=False, error="failed", data={"details": ["original"]})
    await store.store("two", failed)
    shown = await store.get_failed()
    shown[0].data["details"].append("changed")
    shown[0].success = True
    assert (await store.get("two")).data == {"details": ["original"]}
    assert len(await store.get_failed()) == 1


async def test_waiters_get_independent_copies() -> None:
    """Each notified waiter receives a separate snapshot."""
    store = InMemoryResultStore()
    a = asyncio.create_task(store.wait("id", timeout=2))
    b = asyncio.create_task(store.wait("id", timeout=2))
    await asyncio.sleep(0)
    assert store.get_stats()["pending_waiters"] == 1
    await store.store("id", JobResult.ok({"items": []}))
    first, second = await asyncio.gather(a, b)
    assert first is not None
    assert second is not None
    first.data["items"].append("private mutation")
    assert second.data == {"items": []}
    assert (await store.get("id")).data == {"items": []}
    assert store.get_stats()["pending_waiters"] == 0


async def test_failed_copy_does_not_evict_overwrite_or_wake_waiters() -> None:
    """A failed copy has no effect on entries, statistics or waiters."""
    store = InMemoryResultStore(max_size=1)
    await store.store("a", JobResult.ok({"value": 1}))
    before = store.get_stats().copy()
    waiter = asyncio.create_task(store.wait("b", timeout=2))
    await asyncio.sleep(0)
    assert store.get_stats()["pending_waiters"] == 1
    for job_id in ("a", "b"):
        with pytest.raises(
            TaskQueueError, match="Unable to snapshot task result"
        ) as error:
            await store.store(job_id, JobResult.ok(CopyFailure()))
        assert "PRIVATE_COPY_ERROR" not in "".join(
            traceback.format_exception(error.value)
        )
        assert error.value.__context__ is None
        assert not waiter.done()
        assert (await store.get("a")).data == {"value": 1}
        assert await store.get("b") is None
        assert store.get_stats()["stored"] == before["stored"]
        assert store.get_stats()["total_stored"] == before["total_stored"]
    await store.store("b", JobResult.ok({"value": 2}))
    received = await asyncio.wait_for(waiter, 1)
    assert received is not None
    assert received.data == {"value": 2}
    assert await store.get("a") is None


async def test_self_copying_result_object_is_rejected() -> None:
    """A copy hook cannot return the same top-level result."""
    store = InMemoryResultStore()
    with pytest.raises(TaskQueueError, match="Unable to snapshot task result"):
        await store.store("id", SelfCopyResult(success=True))
    assert await store.get("id") is None


async def test_worker_result_copy_failure_occurs_after_handler_effect() -> None:
    """The worker failure path cannot roll back already completed effects."""
    queue = MemoryTaskQueue()
    store = InMemoryResultStore()
    dlq = DeadLetterQueue()
    effects: list[str] = []

    async def handler() -> CopyFailure:
        effects.append("executed")
        return CopyFailure()

    worker = TaskWorker(
        "worker",
        queue,
        {"work": handler},
        services=TaskWorkerServices(result_store=store, dead_letter_queue=dlq),
    )
    assert (await queue.enqueue(JobProtocol(id="id", name="work"))).is_ok()
    job = await queue.dequeue()
    assert job is not None
    await worker._process_delivery(job)
    assert effects == ["executed"]
    failed = await store.get("id")
    assert failed is not None
    assert failed.success is False
    assert "PRIVATE_COPY_ERROR" not in (failed.error or "")
    record = dlq.get("id")
    assert record is not None
    assert record.job.result is not None
    assert record.job.result.success is False
    assert await queue.get_job("id") is None
