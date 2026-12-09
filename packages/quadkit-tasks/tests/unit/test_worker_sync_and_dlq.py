"""Tests for sync handler execution, DLQ routing, and worker-loop resilience."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from quadkit.result import Ok
from quadkit.tasks.execution.worker import TaskWorker
from quadkit.tasks.models.job import JobProtocol, JobResult


@pytest.mark.asyncio
async def test_run_handler_supports_sync_handlers():
    """Sync handlers are executed correctly through the worker wrapper."""

    # Arrange
    def sync_handler(x):
        return x * 2

    worker = TaskWorker(
        "worker-1",
        queue=AsyncMock(),
        handler_registry={"double": sync_handler},
    )
    job = JobProtocol(id="job-1", name="double", args=(3,), max_retries=0)

    # Act
    result = await worker._run_handler(sync_handler, job)

    # Assert
    assert result == 6


@pytest.mark.asyncio
async def test_worker_defaults_to_in_memory_dlq_not_main_queue():
    """Failed jobs are stored separately instead of recursively re-enqueued."""
    queue = AsyncMock()
    worker = TaskWorker("worker-1", queue, handler_registry={})
    job = JobProtocol(id="job-1", name="fail", status="failed")
    await worker._send_to_dlq(job, "Task failed (ValueError)")
    assert worker.dlq.get(job.id) is not None
    queue.enqueue.assert_not_awaited()


@pytest.mark.asyncio
async def test_work_loop_survives_unexpected_exception():
    """Unexpected dequeue failures are logged and do not kill the worker loop."""

    class UnexpectedWorkerError(Exception):
        pass

    queue = AsyncMock()
    dequeue_calls = 0

    worker = TaskWorker("worker-1", queue=queue, handler_registry={})
    worker.logger = MagicMock()
    worker.running = True

    async def dequeue_side_effect():
        nonlocal dequeue_calls
        dequeue_calls += 1
        if dequeue_calls == 1:
            raise UnexpectedWorkerError("boom")
        worker.running = False

    queue.dequeue.side_effect = dequeue_side_effect

    with patch(
        "quadkit.tasks.execution._concurrency.asyncio.sleep",
        new=AsyncMock(),
    ):
        await worker._work_loop()

    assert dequeue_calls == 2
    worker.logger.error.assert_called_once_with(
        "worker_loop.unexpected_error",
        error_type="UnexpectedWorkerError",
    )
    worker.logger.exception.assert_not_called()


@pytest.mark.asyncio
async def test_work_loop_executes_dequeued_job_protocol_directly():
    """Dequeued JobProtocol instances should execute without adapter conversion."""

    queue = AsyncMock()
    job = JobProtocol(id="job-3", name="queued-job")
    dequeue_calls = 0

    worker = TaskWorker("worker-1", queue=queue, handler_registry={})
    worker.logger = MagicMock()
    worker.running = True
    from quadkit.result import Ok

    worker._execute_job = AsyncMock(return_value=Ok(None))
    # The merged settlement checks the acknowledgement's return value: a
    # non-None result means the broker's answer is unknown. An AsyncMock's
    # default return is another Mock, so it must be pinned to None here.
    queue.ack.return_value = None

    async def dequeue_side_effect():
        nonlocal dequeue_calls
        dequeue_calls += 1
        if dequeue_calls == 1:
            return job
        worker.running = False
        return None

    queue.dequeue.side_effect = dequeue_side_effect

    with patch(
        "quadkit.tasks.execution._concurrency.asyncio.sleep",
        new=AsyncMock(),
    ):
        await worker._work_loop()

    assert dequeue_calls == 2
    worker._execute_job.assert_awaited_once_with(job)
    queue.ack.assert_awaited_once_with(job.id)
    worker.logger.exception.assert_not_called()
