"""Memory queue requeue snapshot and failure boundaries."""

from __future__ import annotations

import asyncio
import traceback
from typing import Any
from unittest.mock import MagicMock

import pytest

from quadkit.tasks.backends.memory import MemoryTaskQueue
from quadkit.tasks.exceptions import TaskValidationError
from quadkit.tasks.execution.worker import TaskWorker
from quadkit.tasks.models.job import JobProtocol


class _CopyFailure:
    def __deepcopy__(self, memo: dict[int, Any]) -> Any:
        """Reject copying with a sensitive application exception."""
        raise RuntimeError("PRIVATE_COPY_SENTINEL")


class _ReadOnlyRetry(JobProtocol):
    def __deepcopy__(self, memo: dict[int, Any]) -> JobProtocol:
        """Copy into a job that rejects changes to its ID."""
        result = _ReadOnlyRetry(id=self.id, name=self.name, created_at=0)
        result.sealed = True
        return result

    def __setattr__(self, name: str, value: Any) -> None:
        """Reject identity assignment after the copy is sealed."""
        if name == "id" and getattr(self, "sealed", False):
            raise RuntimeError("PRIVATE_SETTER_SENTINEL")
        super().__setattr__(name, value)


class _ScheduleChangesOnCopy(JobProtocol):
    def __deepcopy__(self, memo: dict[int, Any]) -> JobProtocol:
        """Copy normally at enqueue, but produce an invalid retry schedule."""
        if self.name == "first":
            return _ScheduleChangesOnCopy(id=self.id, name="second", created_at=0)
        return JobProtocol(
            id=self.id, name=self.name, created_at=0, scheduled_at=float("nan")
        )


async def test_requeue_captures_changes_but_detaches_retained_delivery() -> None:
    """Changes before nack survive, but changes after nack cannot affect redelivery."""
    queue = MemoryTaskQueue()
    source = JobProtocol(id="id", name="work", created_at=0, kwargs={"values": [1]})
    assert (await queue.enqueue(source)).is_ok()
    delivery = await queue.dequeue()
    assert delivery is not None
    delivery.name = "updated"
    delivery.id = "changed"
    delivery.kwargs["values"].append(2)
    delivery.depends_on.append("dep")
    await queue.nack("id")
    assert delivery.id == "changed"
    delivery.id = "stale"
    delivery.name = "stale"
    delivery.kwargs["values"].append(3)
    delivery.depends_on.append("stale")
    delivery.scheduled_at = float("nan")
    peek = await queue.get_job("id")
    assert peek is not None
    assert peek.id == "id"
    assert peek.name == "updated"
    assert peek.kwargs == {"values": [1, 2]}
    assert peek.depends_on == ["dep"]
    retry = await queue.dequeue()
    assert retry is not None
    assert retry is not delivery
    assert retry.id == "id"
    assert retry.name == "updated"
    assert retry.kwargs == {"values": [1, 2]}
    assert retry.depends_on == ["dep"]
    await queue.ack("id")
    assert await queue.get_job("id") is None


async def test_failed_requeue_copy_retains_original_for_repair() -> None:
    """Failed snapshot does not lose the in-flight delivery or reserve another ID."""
    queue = MemoryTaskQueue()
    assert (
        await queue.enqueue(JobProtocol(id="id", name="work", created_at=0))
    ).is_ok()
    delivery = await queue.dequeue()
    assert delivery is not None
    delivery.id = "changed"
    delivery.kwargs["payload"] = _CopyFailure()
    with pytest.raises(
        TaskValidationError, match="Unable to snapshot queued task"
    ) as error:
        await queue.nack("id")
    assert error.value.__context__ is None
    assert "PRIVATE_COPY_SENTINEL" not in "".join(
        traceback.format_exception(error.value)
    )
    assert delivery.id == "changed"
    assert await queue.get_task_count() == 0
    assert (await queue.enqueue(JobProtocol(id="id", name="other"))).is_err()
    del delivery.kwargs["payload"]
    assert await queue.get_job("id") is not None
    await queue.nack("id")
    assert await queue.get_task_count() == 1
    retry = await queue.dequeue()
    assert retry is not None
    assert retry.id == "id"
    await queue.ack("id")


async def test_copy_induced_invalid_schedule_cannot_leave_flight() -> None:
    """Validate the copied retry, not just the original delivery."""
    queue = MemoryTaskQueue()
    assert (await queue.enqueue(_ScheduleChangesOnCopy(id="id", name="first"))).is_ok()
    delivery = await queue.dequeue()
    assert delivery is not None
    with pytest.raises(TaskValidationError, match="scheduled_at"):
        await queue.nack("id")
    assert await queue.get_task_count() == 0
    assert (await queue.enqueue(JobProtocol(id="id", name="other"))).is_err()
    await queue.nack("id", requeue=False)
    assert (await queue.enqueue(JobProtocol(id="id", name="other"))).is_ok()


async def test_id_restore_failure_retains_inflight_and_sanitizes_error() -> None:
    """A copied job with a failing ID setter cannot enter the pending heap."""
    queue = MemoryTaskQueue()
    assert (await queue.enqueue(_ReadOnlyRetry(id="id", name="work"))).is_ok()
    assert await queue.dequeue() is not None
    with pytest.raises(
        TaskValidationError, match="Unable to snapshot queued task"
    ) as error:
        await queue.nack("id")
    assert error.value.__context__ is None
    assert "PRIVATE_SETTER_SENTINEL" not in "".join(
        traceback.format_exception(error.value)
    )
    assert await queue.get_task_count() == 0
    assert (await queue.enqueue(JobProtocol(id="id", name="other"))).is_err()
    await queue.nack("id", requeue=False)
    assert (await queue.enqueue(JobProtocol(id="id", name="other"))).is_ok()


async def test_cancelled_requeue_waiting_for_lock_keeps_delivery_inflight() -> None:
    """Cancellation before queue lock acquisition cannot partially requeue a job."""
    queue = MemoryTaskQueue()
    assert (await queue.enqueue(JobProtocol(id="id", name="work"))).is_ok()
    assert await queue.dequeue() is not None
    async with queue._lock:
        pending = asyncio.create_task(queue.nack("id"))
        await asyncio.sleep(0)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    assert await queue.get_task_count() == 0
    assert await queue.get_job("id") is not None
    await queue.nack("id")
    assert (await queue.dequeue()).id == "id"


async def test_worker_cancellation_with_uncopyable_delivery_leaves_it_inflight() -> (
    None
):
    """A failed requeue does not mask cancellation or acknowledge the job."""
    queue = MemoryTaskQueue()
    entered = asyncio.Event()

    async def handler() -> None:
        entered.set()
        await asyncio.Event().wait()

    worker = TaskWorker("worker", queue, {"work": handler})
    worker.logger = MagicMock()
    assert (await queue.enqueue(JobProtocol(id="id", name="work"))).is_ok()
    delivery = await queue.dequeue()
    assert delivery is not None
    pending = asyncio.create_task(worker._process_delivery(delivery))
    await asyncio.wait_for(entered.wait(), 2)
    delivery.kwargs["value"] = _CopyFailure()
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    worker.logger.error.assert_called_once_with(
        "worker_requeue_failed", error_type="TaskValidationError"
    )
    assert await queue.get_task_count() == 0
    assert (await queue.enqueue(JobProtocol(id="id", name="other"))).is_err()
    del delivery.kwargs["value"]
    await queue.nack("id")
    retry = await queue.dequeue()
    assert retry is not None
    assert retry.id == "id"
