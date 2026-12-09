"""Producer APIs must return the backend-assigned ID only after acknowledgement."""

from __future__ import annotations

import asyncio
import traceback
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.contracts.infra.tasks import TaskQueueError, TaskQueueOutcomeUnknownError
from quadkit.result import Err, Ok
from quadkit.tasks import MemoryTaskQueue, ScheduledTask, TaskProvider, task
import quadkit.tasks.decorators as task_decorators
from quadkit.tasks.exceptions import QueueFullError
from quadkit.tasks.models.job import JobProtocol


@pytest.fixture
def producer_tasks(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Any]:
    """Isolate decorated functions and classes from global task discovery."""
    monkeypatch.setattr(task_decorators, "_REGISTERED_TASKS", {})

    @task(name="probe")
    async def probe(value: str) -> str:
        return value

    @task(name="class-probe")
    class ProbeTask(ScheduledTask):
        async def execute(self, value: str) -> str:
            return value

    return probe, ProbeTask


async def _submit(mode: str, queue: Any, tasks: tuple[Any, Any]) -> Any:
    if mode == "provider":
        return await TaskProvider(queue=queue, enable_scheduler=False).enqueue_job(
            JobProtocol(id="caller-id", name="probe", kwargs={"value": "x"})
        )
    return await (tasks[0] if mode == "function" else tasks[1]).apply_async(
        queue, value="x"
    )


@pytest.mark.parametrize("mode", ["provider", "function", "class"])
async def test_returns_assigned_id_without_mutating_submitted_job(
    mode: str, producer_tasks: tuple[Any, Any]
) -> None:
    """Return the queue ID rather than the caller's original ID or a live queue object."""
    queue = MagicMock()
    queue.enqueue = AsyncMock(return_value=Ok("backend-id"))
    result = await _submit(mode, queue, producer_tasks)
    submitted = queue.enqueue.call_args.args[0]
    assert submitted.id != "backend-id"
    if mode == "provider":
        assert result == "backend-id"
    else:
        assert result.id == "backend-id"
        assert result is not submitted
        assert result.kwargs == {"value": "x"}
    queue.enqueue.assert_awaited_once()


@pytest.mark.parametrize("mode", ["provider", "function", "class"])
async def test_typed_queue_rejection_is_propagated(
    mode: str, producer_tasks: tuple[Any, Any]
) -> None:
    """Preserve the queue's explicit typed rejection instead of returning a job."""
    error = QueueFullError("capacity reached")
    queue = MagicMock()
    queue.enqueue = AsyncMock(return_value=Err(error))
    with pytest.raises(QueueFullError) as caught:
        await _submit(mode, queue, producer_tasks)
    assert caught.value is error
    queue.enqueue.assert_awaited_once()


@pytest.mark.parametrize("mode", ["provider", "function", "class"])
@pytest.mark.parametrize(
    "outcome", [None, True, "id", Ok(None), Ok(""), Ok("  "), Err("secret")]
)
async def test_malformed_acknowledgement_is_unknown(
    mode: str, outcome: Any, producer_tasks: tuple[Any, Any]
) -> None:
    """Malformed results never masquerade as successful enqueue receipts."""
    queue = MagicMock()
    queue.enqueue = AsyncMock(return_value=outcome)
    with pytest.raises(TaskQueueOutcomeUnknownError, match="outcome is unknown") as caught:
        await _submit(mode, queue, producer_tasks)
    assert "secret" not in "".join(traceback.format_exception(caught.value))
    queue.enqueue.assert_awaited_once()


@pytest.mark.parametrize("mode", ["provider", "function", "class"])
async def test_queue_infrastructure_exception_is_redacted_as_unknown(
    mode: str, producer_tasks: tuple[Any, Any]
) -> None:
    """An infrastructure exception might be raised after insertion.

    The message is replaced rather than forwarded: the backend's text can carry
    credentials, and the caller must not be told its details.
    """
    queue = MagicMock()
    queue.enqueue = AsyncMock(side_effect=ConnectionError("private-details"))
    with pytest.raises(TaskQueueOutcomeUnknownError, match="outcome is unknown") as caught:
        await _submit(mode, queue, producer_tasks)
    assert "private-details" not in "".join(traceback.format_exception(caught.value))
    assert caught.value.__suppress_context__


@pytest.mark.parametrize("mode", ["provider", "function", "class"])
async def test_raised_typed_rejection_keeps_its_meaning(
    mode: str, producer_tasks: tuple[Any, Any]
) -> None:
    """A raised ``TaskQueueError`` is a rejection, not an unknown outcome.

    The two are opposite facts for a caller that already committed work: a
    rejection means no job exists, an unknown outcome means one may. Collapsing
    them would let the caller claim the queue refused a job it actually took.
    """
    queue = MagicMock()
    queue.enqueue = AsyncMock(side_effect=TaskQueueError("private-details"))
    with pytest.raises(TaskQueueError) as caught:
        await _submit(mode, queue, producer_tasks)
    assert not isinstance(caught.value, TaskQueueOutcomeUnknownError)


@pytest.mark.parametrize("mode", ["provider", "function", "class"])
async def test_cancellation_propagates(
    mode: str, producer_tasks: tuple[Any, Any]
) -> None:
    """Cancellation is not converted to a queue error or an accepted receipt."""
    entered = asyncio.Event()
    queue = MagicMock()

    async def enqueue(_job: JobProtocol) -> None:
        entered.set()
        await asyncio.Event().wait()

    queue.enqueue = AsyncMock(side_effect=enqueue)
    pending = asyncio.create_task(_submit(mode, queue, producer_tasks))
    await asyncio.wait_for(entered.wait(), 2)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending


@pytest.mark.parametrize("mode", ["provider", "function", "class"])
async def test_hook_exception_after_real_memory_queue_insertion_is_unknown(
    mode: str, producer_tasks: tuple[Any, Any]
) -> None:
    """A producer error can coexist with a task already present in the queue."""
    queue = MemoryTaskQueue()
    hooks = AsyncMock()
    hooks.call_action.side_effect = RuntimeError("private-hook-details")
    queue.set_hook_registry(hooks)
    with pytest.raises(TaskQueueOutcomeUnknownError, match="outcome is unknown") as caught:
        await _submit(mode, queue, producer_tasks)
    assert "private-hook-details" not in "".join(
        traceback.format_exception(caught.value)
    )
    assert await queue.get_task_count() == 1


@pytest.mark.parametrize("mode", ["function", "class"])
async def test_decorated_receipt_is_detached_from_memory_queue(
    mode: str, producer_tasks: tuple[Any, Any]
) -> None:
    """The returned job is a receipt, not the object held in the memory queue."""
    queue = MemoryTaskQueue()
    receipt = await _submit(mode, queue, producer_tasks)
    queued = await queue.dequeue()
    assert queued is not None
    assert receipt.id == queued.id
    assert receipt is not queued
    receipt.id = "changed-after-acceptance"
    assert queued.id != receipt.id
