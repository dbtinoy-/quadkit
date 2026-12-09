"""Worker queue transitions: success, failure and interrupted execution."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from quadkit.contracts.infra.tasks import TaskQueueError
from quadkit.result import Err, Ok
from quadkit.tasks.backends.memory import MemoryTaskQueue
from quadkit.tasks.di.provider import TaskProvider
from quadkit.tasks.exceptions import QueueFullError
from quadkit.tasks.execution._failure_handling import send_to_dlq
from quadkit.tasks.execution.worker import TaskWorker, TaskWorkerServices
from quadkit.tasks.models.job import JobProtocol, JobResult


class ObservedMemoryQueue(MemoryTaskQueue):
    """Memory queue with a settlement signal for integration tests."""

    def __init__(self) -> None:
        super().__init__()
        self.settled = asyncio.Event()

    async def ack(self, task_id: str) -> None:
        """Acknowledge and wake the test."""
        await super().ack(task_id)
        self.settled.set()

    async def nack(self, task_id: str, requeue: bool = True) -> None:
        """Negatively acknowledge and wake the test."""
        await super().nack(task_id, requeue=requeue)
        self.settled.set()


@pytest.mark.parametrize("fail", [False, True])
async def test_real_worker_settles_memory_queue_after_handler(fail: bool) -> None:
    """Exercise the stated transition."""
    queue = ObservedMemoryQueue()
    dlq = MagicMock()
    # The merged dead-letter path treats any non-None return as an unknown
    # storage outcome, so the mock must acknowledge with None like a real
    # DeadLetterQueue.add does.
    dlq.add.return_value = None
    calls: list[str] = []

    async def handler(value: str) -> None:
        calls.append(value)
        if fail:
            raise ValueError("private handler detail")

    worker = TaskWorker(
        "test",
        queue,
        {"do": handler},
        services=TaskWorkerServices(dead_letter_queue=dlq),
    )
    await queue.enqueue(JobProtocol(id="one", name="do", args=("hello",)))
    await worker.start()
    try:
        await asyncio.wait_for(queue.settled.wait(), timeout=5)
    finally:
        await worker.stop()
    assert calls == ["hello"]
    assert await queue.get_task_count() == 0
    assert await queue.get_job("one") is None
    assert dlq.add.call_count == int(fail)


async def test_worker_stop_requeues_interrupted_memory_job() -> None:
    """Exercise the stated transition."""
    queue = ObservedMemoryQueue()
    entered = asyncio.Event()

    async def handler() -> None:
        entered.set()
        await asyncio.Event().wait()

    worker = TaskWorker("test", queue, {"do": handler})
    await queue.enqueue(JobProtocol(id="one", name="do"))
    await worker.start()
    await asyncio.wait_for(entered.wait(), timeout=5)
    await worker.stop()
    assert queue.settled.is_set()
    assert await queue.get_task_count() == 1
    assert (await queue.dequeue()).id == "one"


async def test_unexpected_execution_failure_requeues_not_acknowledges() -> None:
    """Exercise the stated transition."""
    queue = AsyncMock()
    job = JobProtocol(id="one", name="do")
    worker = TaskWorker("test", queue, {})
    worker.logger = MagicMock()
    worker.running = True

    async def dequeue():
        worker.running = False
        return job

    queue.dequeue.side_effect = dequeue
    worker._execute_job = AsyncMock(side_effect=RuntimeError("private"))
    with patch("quadkit.tasks.execution._concurrency.asyncio.sleep", new=AsyncMock()):
        await worker._work_loop()
    queue.nack.assert_awaited_once_with("one", requeue=True)
    queue.ack.assert_not_awaited()
    assert "private" not in str(worker.logger.mock_calls)


async def test_ack_failure_is_not_followed_by_a_second_settlement() -> None:
    """Exercise the stated transition."""
    queue = AsyncMock()
    job = JobProtocol(id="one", name="do")
    worker = TaskWorker("test", queue, {})
    worker.logger = MagicMock()
    worker.running = True

    async def dequeue():
        worker.running = False
        return job

    queue.dequeue.side_effect = dequeue
    queue.ack.side_effect = RuntimeError("unknown outcome")
    worker._execute_job = AsyncMock(return_value=Ok(JobResult.ok()))
    with patch("quadkit.tasks.execution._concurrency.asyncio.sleep", new=AsyncMock()):
        await worker._work_loop()
    queue.ack.assert_awaited_once_with("one")
    queue.nack.assert_not_awaited()
    assert "unknown outcome" not in str(worker.logger.mock_calls)


async def test_dead_letter_write_failure_is_reported_as_unknown_outcome() -> None:
    """A rejected DLQ write must not be logged as a success.

    This replaces base's test for the ``dlq is None`` re-enqueue fallback. That
    fallback was dropped in the merge because ``dlq`` is not optional on this
    side -- ``TaskWorker`` always holds one (an in-memory ``DeadLetterQueue()``
    when none is injected), so the branch had no reachable caller, and
    re-enqueueing a terminal failure onto the main queue would contradict the
    settlement policy. What still matters is the property base was protecting:
    a storage rejection is never reported as success.
    """
    dlq = MagicMock()
    dlq.add = MagicMock(return_value=Err(QueueFullError("no capacity")))
    logger = MagicMock()
    with pytest.raises(TaskQueueError, match="outcome is unknown"):
        await send_to_dlq(
            dlq,
            JobProtocol(id="one", name="do"),
            "failed",
            logger_instance=logger,
        )
    logger.info.assert_not_called()


async def test_provider_returns_queue_assigned_id() -> None:
    """Exercise the stated transition."""
    queue = AsyncMock()
    queue.enqueue.return_value = Ok("backend-id")
    provider = TaskProvider(queue=queue, worker_count=0, enable_scheduler=False)
    assert (
        await provider.enqueue_job(JobProtocol(id="client-id", name="do"))
        == "backend-id"
    )


async def test_drain_waits_for_queue_acknowledgement() -> None:
    """Drain includes settlement, not just the handler body."""
    ack_started = asyncio.Event()
    finish_ack = asyncio.Event()
    queue = ObservedMemoryQueue()
    original_ack = queue.ack

    async def slow_ack(task_id: str) -> None:
        ack_started.set()
        await finish_ack.wait()
        await original_ack(task_id)

    queue.ack = slow_ack

    async def handler() -> None:
        return None

    worker = TaskWorker("test", queue, {"do": handler})
    await queue.enqueue(JobProtocol(id="one", name="do"))
    await worker.start()
    await asyncio.wait_for(ack_started.wait(), timeout=5)
    stopping = asyncio.create_task(worker.stop(drain=True, timeout=3))
    try:
        done, _ = await asyncio.wait({stopping}, timeout=0.2)
        assert not done
    finally:
        finish_ack.set()
        await asyncio.wait_for(stopping, timeout=5)
    assert await queue.get_job("one") is None


async def test_dead_letter_rejection_requeues_original_delivery() -> None:
    """A failed dead-letter write must not settle the original as terminal.

    The settlement policy changed in review: this branch raises
    ``TaskQueueError`` from the failure handler *before* any acknowledgement,
    so the queue never hears that the job succeeded. The work loop then takes
    its exception path, which requeues the delivery for retry. Base's version
    reached the same requeue by explicitly nacking a job it had already
    acknowledged -- those are not the same thing, and the ack is the one that
    could lose the job.
    """
    queue = AsyncMock(spec=["dequeue", "enqueue", "ack", "nack"])
    queue.ack = AsyncMock()
    queue.nack = AsyncMock()
    queue.enqueue = AsyncMock(return_value=Err(QueueFullError("private reason")))
    # A DLQ whose write reports "unknown outcome" -- the only way this path is
    # reached now that the `dlq is None` re-enqueue fallback is gone. Without
    # an injected DLQ the worker holds an in-memory DeadLetterQueue whose add()
    # succeeds, and the delivery is correctly settled with ack.
    dlq = MagicMock()
    dlq.add = MagicMock(return_value=Err(QueueFullError("private reason")))

    async def handler() -> None:
        raise ValueError("private error")

    worker = TaskWorker(
        "test",
        queue,
        {"do": handler},
        services=TaskWorkerServices(dead_letter_queue=dlq),
    )
    worker.logger = MagicMock()
    worker.running = True

    async def dequeue():
        worker.running = False
        return JobProtocol(id="one", name="do")

    queue.dequeue = AsyncMock(side_effect=dequeue)
    with patch("quadkit.tasks.execution._concurrency.asyncio.sleep", new=AsyncMock()):
        await worker._work_loop()
    # Never acknowledged: the DLQ write failed, so the outcome is unknown.
    queue.ack.assert_not_awaited()
    # Requeued for retry, by the work loop's exception path.
    queue.nack.assert_awaited_once_with("one", requeue=True)
    assert "private" not in str(worker.logger.mock_calls)


async def test_drain_waits_for_in_progress_dequeue_then_settles() -> None:
    """A dequeue already in progress is part of graceful drain."""
    entered = asyncio.Event()
    release = asyncio.Event()
    queue = AsyncMock()
    job = JobProtocol(id="one", name="do")

    async def dequeue() -> JobProtocol:
        entered.set()
        await release.wait()
        return job

    queue.dequeue.side_effect = dequeue
    calls: list[str] = []

    async def handler() -> None:
        calls.append("ran")

    worker = TaskWorker("test", queue, {"do": handler})
    await worker.start()
    await asyncio.wait_for(entered.wait(), 5)
    stopping = asyncio.create_task(worker.stop(drain=True, timeout=3))
    try:
        done, _ = await asyncio.wait({stopping}, timeout=0.2)
        assert not done
    finally:
        release.set()
        await asyncio.wait_for(stopping, 5)
    assert calls == ["ran"]
    queue.ack.assert_awaited_once_with("one")


async def test_failed_requeue_does_not_mask_stop_or_log_secrets() -> None:
    """A backend failure in best-effort requeue preserves cancellation."""
    queue = AsyncMock()
    entered = asyncio.Event()

    async def handler() -> None:
        entered.set()
        await asyncio.Event().wait()

    queue.dequeue.return_value = JobProtocol(id="one", name="do")
    queue.nack.side_effect = RuntimeError("private broker URL")
    worker = TaskWorker("test", queue, {"do": handler})
    worker.logger = MagicMock()
    await worker.start()
    await asyncio.wait_for(entered.wait(), 5)
    await worker.stop()
    queue.nack.assert_awaited_once_with("one", requeue=True)
    assert "private broker URL" not in str(worker.logger.mock_calls)
    # One event name for one operator question: every requeue path means "the
    # delivery went back for retry and the nack did not confirm", so they all
    # log `worker_requeue_failed`.
    assert any(
        call.args == ("worker_requeue_failed",)
        for call in worker.logger.error.call_args_list
    )


async def test_worker_can_restart_after_draining() -> None:
    """A drained worker resets its drain state on the next start."""
    queue = ObservedMemoryQueue()
    calls: list[str] = []

    async def handler(value: str) -> None:
        calls.append(value)

    worker = TaskWorker("test", queue, {"do": handler})
    for value in ("first", "second"):
        queue.settled.clear()
        await queue.enqueue(JobProtocol(id=value, name="do", args=(value,)))
        await worker.start()
        try:
            await asyncio.wait_for(queue.settled.wait(), timeout=5)
        finally:
            await worker.stop(drain=True)
    assert calls == ["first", "second"]
