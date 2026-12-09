"""Worker delivery settlement and dead-letter failure boundaries."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.contracts.infra.tasks import TaskQueueError
from quadkit.result import Err, Ok
from quadkit.tasks.backends.memory import MemoryTaskQueue
from quadkit.tasks.dlq.core import DeadLetterQueue
from quadkit.tasks.dlq.persistent import PersistentDeadLetterQueue
from quadkit.tasks.execution.worker import TaskWorker, TaskWorkerServices
from quadkit.tasks.models.job import JobProtocol


async def _enqueue_and_take(queue: MemoryTaskQueue, job: JobProtocol) -> JobProtocol:
    assert (await queue.enqueue(job)).is_ok()
    delivered = await queue.dequeue()
    assert delivered is not None
    return delivered


async def test_successful_execution_acknowledges_memory_delivery() -> None:
    """A completed job is removed from the queue's in-flight tracking."""
    queue = MemoryTaskQueue()
    calls: list[str] = []

    async def handler() -> None:
        calls.append("ran")

    worker = TaskWorker("w", queue, {"work": handler})
    job = await _enqueue_and_take(queue, JobProtocol(id="job", name="work"))
    await worker._process_delivery(job)
    assert calls == ["ran"]
    assert job.id not in queue._in_flight
    assert await queue.get_task_count() == 0


@pytest.mark.parametrize("persistent", [False, True])
async def test_failed_execution_acknowledges_only_after_dlq_write(
    persistent: bool,
) -> None:
    """Both supported DLQs store the failure before the original is settled."""
    queue = MemoryTaskQueue()
    dlq: Any = PersistentDeadLetterQueue() if persistent else DeadLetterQueue()

    async def handler() -> None:
        raise RuntimeError("private handler detail")

    worker = TaskWorker(
        "w",
        queue,
        {"work": handler},
        services=TaskWorkerServices(dead_letter_queue=dlq),
    )
    job = await _enqueue_and_take(queue, JobProtocol(id="job", name="work"))
    await worker._process_delivery(job)
    record = await dlq.get(job.id) if persistent else dlq.get(job.id)
    assert record is not None
    assert "private handler detail" not in record.error
    assert job.id not in queue._in_flight
    assert await queue.get_task_count() == 0


async def test_failed_dlq_write_requeues_original_delivery() -> None:
    """A failed dead-letter write cannot silently acknowledge or enqueue a DLQ job."""
    queue = MemoryTaskQueue()
    dlq = MagicMock()
    dlq.add.side_effect = RuntimeError("private storage detail")

    async def handler() -> None:
        raise ValueError("handler failed")

    worker = TaskWorker(
        "w",
        queue,
        {"work": handler},
        services=TaskWorkerServices(dead_letter_queue=dlq),
    )
    job = await _enqueue_and_take(queue, JobProtocol(id="job", name="work"))
    with pytest.raises(TaskQueueError, match="Dead-letter storage outcome is unknown"):
        await worker._process_delivery(job)
    assert await queue.get_task_count() == 1
    retried = await queue.dequeue()
    assert retried is not None
    assert retried.id == "job"
    assert retried.name == "work"


@pytest.mark.parametrize("outcome", [Ok(None), Err(ValueError("handler"))])
async def test_settlement_uses_original_delivery_id(outcome: Any) -> None:
    """Conversion of a task to a job must not change which delivery is acked."""
    queue = MagicMock()
    queue.ack = AsyncMock(return_value=None)
    worker = TaskWorker("w", queue, {})
    worker._execute_job = AsyncMock(return_value=outcome)
    task = MagicMock(id="delivery-id")
    task.to_job.return_value = JobProtocol(id="different-job-id", name="work")
    await worker._process_delivery(task)
    queue.ack.assert_awaited_once_with("delivery-id")
    queue.nack.assert_not_called()


@pytest.mark.parametrize("invalid", [None, True, "ok"])
async def test_invalid_execution_outcome_requeues(invalid: Any) -> None:
    """A malformed worker result cannot settle the original delivery as done."""
    queue = MagicMock()
    queue.nack = AsyncMock(return_value=None)
    queue.ack = AsyncMock()
    worker = TaskWorker("w", queue, {})
    worker._execute_job = AsyncMock(return_value=invalid)
    with pytest.raises(TypeError, match="Invalid worker execution result"):
        await worker._process_delivery(JobProtocol(id="job", name="work"))
    queue.nack.assert_awaited_once_with("job", requeue=True)
    queue.ack.assert_not_awaited()


@pytest.mark.parametrize("ack_failure", [True, False])
async def test_ack_failure_does_not_trigger_nack(ack_failure: bool) -> None:
    """An ack might have succeeded despite an exception or malformed response."""
    queue = MagicMock()
    queue.ack = AsyncMock(
        side_effect=ConnectionError("private") if ack_failure else None,
        return_value=False,
    )
    queue.nack = AsyncMock()
    worker = TaskWorker("w", queue, {})
    worker._execute_job = AsyncMock(return_value=Ok(None))
    with pytest.raises((ConnectionError, RuntimeError)):
        await worker._process_delivery(JobProtocol(id="job", name="work"))
    queue.nack.assert_not_awaited()


async def test_cancelled_execution_attempts_requeue_and_propagates() -> None:
    """Stopping during execution releases a memory delivery when possible."""
    queue = MemoryTaskQueue()
    entered = asyncio.Event()

    async def handler() -> None:
        entered.set()
        await asyncio.Event().wait()

    worker = TaskWorker("w", queue, {"work": handler})
    job = await _enqueue_and_take(queue, JobProtocol(id="job", name="work"))
    pending = asyncio.create_task(worker._process_delivery(job))
    await asyncio.wait_for(entered.wait(), 2)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert await queue.get_task_count() == 1
    retried = await queue.dequeue()
    assert retried is not None
    assert retried.id == job.id


async def test_requeue_failure_is_logged_safely_and_original_error_propagates() -> None:
    """A failed recovery attempt does not leak details or hide the original error."""
    queue = MagicMock()
    queue.nack = AsyncMock(side_effect=ConnectionError("PRIVATE_NACK_SENTINEL"))
    worker = TaskWorker("w", queue, {})
    worker.logger = MagicMock()
    worker._execute_job = AsyncMock(side_effect=RuntimeError("original"))
    with pytest.raises(RuntimeError, match="original"):
        await worker._process_delivery(JobProtocol(id="private-job", name="work"))
    worker.logger.error.assert_called_once_with(
        "worker_requeue_failed", error_type="ConnectionError"
    )
    assert "PRIVATE_NACK_SENTINEL" not in repr(worker.logger.mock_calls)
    assert "private-job" not in repr(worker.logger.mock_calls)


@pytest.mark.parametrize("malformed", [False, "requeued", 1])
async def test_requeue_reports_a_non_none_nack_result_as_unknown(
    malformed: object,
) -> None:
    """A nack that does not return ``None`` has not confirmed the requeue.

    The requeue port is ``nack(...) -> None``, so any other result leaves the
    delivery's state unknown -- it may or may not be back on the queue. The
    original failure still propagates; what must not happen is the worker
    staying silent and an operator assuming a retry is waiting when it is not.
    """
    queue = MagicMock()
    queue.nack = AsyncMock(return_value=malformed)
    worker = TaskWorker("w", queue, {})
    worker.logger = MagicMock()
    worker._execute_job = AsyncMock(side_effect=RuntimeError("original"))
    with pytest.raises(RuntimeError, match="original"):
        await worker._process_delivery(JobProtocol(id="job", name="work"))
    worker.logger.error.assert_called_once_with(
        "worker_requeue_failed", error_type="RuntimeError"
    )
