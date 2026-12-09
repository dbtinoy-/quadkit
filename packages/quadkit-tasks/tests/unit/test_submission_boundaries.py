"""Task submission outcomes and single-instance lock lifecycle."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import pytest

from quadkit.contracts.exceptions import IdempotencyStoreError
from quadkit.contracts.infra.tasks import TaskQueueError, TaskQueueOutcomeUnknownError
from quadkit.result import Err, Ok
from quadkit.tasks.execution.manager import IdempotencyManager, IdempotentTaskManager


class MemoryStore:
    def __init__(self) -> None:
        self.values: dict[str, Any] = {}

    async def get(self, key: str) -> Any:
        return self.values.get(key)

    async def set(self, key: str, value: Any, ttl: float | None = None) -> None:
        self.values[key] = value

    async def delete(self, key: str) -> None:
        self.values.pop(key, None)

    async def acquire(self, key: str, ttl: int) -> bool:
        raise AssertionError("this consumer currently does not claim")


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [None, True, Ok(None), Ok("")])
async def test_unconfirmed_enqueue_never_records_or_acknowledges(outcome: Any) -> None:
    store = MemoryStore()
    queue = AsyncMock()
    queue.enqueue.return_value = outcome
    manager = IdempotentTaskManager(queue, IdempotencyManager(store))
    with pytest.raises(TaskQueueOutcomeUnknownError, match="outcome is unknown") as error:
        await manager.submit_task("private-task", {}, "private-key")
    assert not store.values
    assert manager._submission_locks == {}


@pytest.mark.asyncio
async def test_typed_rejection_is_not_reported_as_an_unknown_outcome() -> None:
    """A typed ``Err`` means the queue refused the job; say so exactly.

    An unknown outcome and a rejection lead a caller that already committed
    work to opposite conclusions -- "a job may exist" versus "none does" -- so
    collapsing them would misreport the queue's answer in one direction or the
    other.
    """
    store = MemoryStore()
    queue = AsyncMock()
    queue.enqueue.return_value = Err(TaskQueueError("secret"))
    manager = IdempotentTaskManager(queue, IdempotencyManager(store))
    with pytest.raises(TaskQueueError) as error:
        await manager.submit_task("private-task", {}, "private-key")
    assert not isinstance(error.value, TaskQueueOutcomeUnknownError)
    assert not store.values
    assert manager._submission_locks == {}


@pytest.mark.asyncio
async def test_raised_queue_error_and_cancel_propagation_do_not_record() -> None:
    store = MemoryStore()
    queue = AsyncMock()
    queue.enqueue.side_effect = RuntimeError("secret")
    manager = IdempotentTaskManager(queue, IdempotencyManager(store))
    with pytest.raises(TaskQueueOutcomeUnknownError, match="outcome is unknown") as error:
        await manager.submit_task("task", {}, "key")
    assert "secret" not in str(error.value)
    assert error.value.__cause__ is None
    queue.enqueue.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await manager.submit_task("task", {}, "key")
    assert not store.values
    assert not manager._submission_locks


@pytest.mark.asyncio
async def test_return_and_replay_queue_assigned_identifier() -> None:
    store = MemoryStore()
    queue = AsyncMock()
    queue.enqueue.return_value = Ok("queue-assigned-id")
    manager = IdempotentTaskManager(queue, IdempotencyManager(store))
    first = await manager.submit_task("task", {}, "key")
    second = await manager.submit_task("task", {}, "key")
    assert first.task_id == second.task_id == "queue-assigned-id"
    queue.enqueue.assert_awaited_once()
    assert not manager._submission_locks


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [Err(TaskQueueError("secret")), Ok(None), False])
async def test_non_none_store_write_result_is_unknown(outcome: Any) -> None:
    store = AsyncMock()
    store.get.return_value = None
    store.set.return_value = outcome
    queue = AsyncMock()
    queue.enqueue.return_value = Ok("accepted")
    manager = IdempotentTaskManager(queue, IdempotencyManager(store))
    with pytest.raises(IdempotencyStoreError, match="outcome is unknown"):
        await manager.submit_task("task", {}, "key")
    queue.enqueue.assert_awaited_once()
    assert not manager._submission_locks


@pytest.mark.asyncio
async def test_failed_completion_does_not_mutate_stored_object() -> None:
    from quadkit.tasks.execution.manager import _RECORD_FORMAT, _request_fingerprint

    record = {
        "format": _RECORD_FORMAT,
        "fingerprint": _request_fingerprint("task", {}),
        "task_id": "id",
        "idempotency_key": "key",
        "status": "submitted",
        "created_at": "2025-01-01T00:00:00+00:00",
        "result": None,
    }
    store = AsyncMock()
    store.get.return_value = record
    store.set.side_effect = RuntimeError("secret")
    with pytest.raises(IdempotencyStoreError, match="outcome is unknown") as error:
        await IdempotencyManager(store).record_completion("key", "result")
    assert record["status"] == "submitted"
    assert record["result"] is None
    assert "secret" not in str(error.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "record",
    [
        {},
        False,
        [],
        {
            "task_id": "id",
            "idempotency_key": "other",
            "status": "submitted",
            "created_at": "2025-01-01",
        },
    ],
)
async def test_invalid_records_fail_closed(record: Any) -> None:
    store = AsyncMock()
    store.get.return_value = record
    manager = IdempotencyManager(store)
    with pytest.raises(IdempotencyStoreError, match="Invalid idempotency record"):
        await manager.check_duplicate("key")
    with pytest.raises(IdempotencyStoreError, match="Invalid idempotency record"):
        await manager.record_completion("key", "result")
    store.set.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_completion_record_reports_unknown() -> None:
    with pytest.raises(IdempotencyStoreError, match="outcome is unknown"):
        await IdempotencyManager(MemoryStore()).record_completion("key", "result")


@pytest.mark.asyncio
async def test_waiter_cancellation_keeps_lock_until_other_users_finish() -> None:
    store = MemoryStore()
    entered, release = asyncio.Event(), asyncio.Event()
    queue = AsyncMock()

    async def enqueue(job: Any) -> Any:
        entered.set()
        await release.wait()
        return Ok(job.id)

    queue.enqueue.side_effect = enqueue
    manager = IdempotentTaskManager(queue, IdempotencyManager(store))
    owner = asyncio.create_task(manager.submit_task("task", {}, "key"))
    await asyncio.wait_for(entered.wait(), 2)
    cancelled = asyncio.create_task(manager.submit_task("task", {}, "key"))
    survivor = asyncio.create_task(manager.submit_task("task", {}, "key"))
    await asyncio.sleep(0)
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    assert len(manager._submission_locks) == 1
    release.set()
    first, second = await asyncio.wait_for(asyncio.gather(owner, survivor), 2)
    assert first.task_id == second.task_id
    queue.enqueue.assert_awaited_once()
    assert manager._submission_locks == {}


@pytest.mark.asyncio
async def test_unique_keys_do_not_leave_lock_metadata() -> None:
    store = MemoryStore()
    queue = AsyncMock()

    async def enqueue(job: Any) -> Any:
        return Ok(job.id)

    queue.enqueue.side_effect = enqueue
    manager = IdempotentTaskManager(queue, IdempotencyManager(store))
    await asyncio.gather(*(manager.submit_task("task", {}, str(i)) for i in range(500)))
    assert len(store.values) == 500
    assert manager._submission_locks == {}


@pytest.mark.parametrize("ttl", [0, -1, True, 1.5])
def test_ttl_must_be_a_positive_integer(ttl: Any) -> None:
    with pytest.raises(ValueError, match="positive integer"):
        IdempotencyManager(MemoryStore(), ttl)


@pytest.mark.asyncio
async def test_actual_memory_queue_roundtrip_and_missing_job_key() -> None:
    from quadkit.tasks.backends.memory import MemoryTaskQueue

    store, queue = MemoryStore(), MemoryTaskQueue()
    manager = IdempotentTaskManager(queue, IdempotencyManager(store))
    first = await manager.submit_task("task", {"arg": 1}, "key")
    duplicate = await manager.submit_task("task", {"arg": 1}, "key")
    job = await queue.dequeue()
    assert job is not None and job.id == first.task_id == duplicate.task_id
    assert job.idempotency_key is None  # not yet integrated with worker tracking
    assert await queue.dequeue() is None


@pytest.mark.asyncio
async def test_queue_hook_failure_after_insert_has_unknown_outcome() -> None:
    from quadkit.tasks.backends.memory import MemoryTaskQueue

    queue, store = MemoryTaskQueue(), MemoryStore()
    hooks = AsyncMock()
    hooks.call_action.side_effect = RuntimeError("private-hook-error")
    queue.set_hook_registry(hooks)
    manager = IdempotentTaskManager(queue, IdempotencyManager(store))
    with pytest.raises(TaskQueueOutcomeUnknownError, match="outcome is unknown") as error:
        await manager.submit_task("task", {}, "key")
    assert "private-hook-error" not in str(error.value)
    assert not store.values
    assert await queue.get_task_count() == 1


@pytest.mark.asyncio
async def test_separate_managers_are_not_a_distributed_claim() -> None:
    from quadkit.tasks.backends.memory import MemoryTaskQueue

    class BarrierStore(MemoryStore):
        def __init__(self) -> None:
            super().__init__()
            self.readers = 0
            self.ready = asyncio.Event()

        async def get(self, key: str) -> Any:
            value = await super().get(key)
            self.readers += 1
            if self.readers == 2:
                self.ready.set()
            await self.ready.wait()
            return value

    store, queue = BarrierStore(), MemoryTaskQueue()
    managers = [
        IdempotentTaskManager(queue, IdempotencyManager(store)) for _ in range(2)
    ]
    results = await asyncio.wait_for(
        asyncio.gather(
            *(manager.submit_task("task", {}, "key") for manager in managers)
        ),
        2,
    )
    assert results[0].task_id != results[1].task_id
    assert await queue.get_task_count() == 2


@pytest.mark.asyncio
async def test_read_error_is_redacted_and_queue_not_called() -> None:
    store = AsyncMock()
    store.get.side_effect = RuntimeError("private-store-detail")
    queue = AsyncMock()
    manager = IdempotentTaskManager(queue, IdempotencyManager(store))
    with pytest.raises(IdempotencyStoreError, match="lookup failed") as error:
        await manager.submit_task("private-task", {}, "private-key")
    assert "private-store-detail" not in str(error.value)
    assert "private-key" not in str(error.value)
    assert error.value.__cause__ is None
    queue.enqueue.assert_not_awaited()
    assert not manager._submission_locks


@pytest.mark.asyncio
async def test_cancelled_record_write_after_enqueue_is_not_success() -> None:
    store = AsyncMock()
    store.get.return_value = None
    store.set.side_effect = asyncio.CancelledError()
    queue = AsyncMock()
    queue.enqueue.return_value = Ok("accepted")
    manager = IdempotentTaskManager(queue, IdempotencyManager(store))
    with pytest.raises(asyncio.CancelledError):
        await manager.submit_task("task", {}, "key")
    queue.enqueue.assert_awaited_once()
    store.set.assert_awaited_once()
    assert not manager._submission_locks


@pytest.mark.asyncio
async def test_custom_manager_malformed_record_outcome_fails_after_enqueue() -> None:
    idempotency = AsyncMock()
    idempotency.generate_key = lambda *args: "key"
    idempotency.check_duplicate.return_value = None
    idempotency.record_submission.return_value = Err(TaskQueueError("private"))
    queue = AsyncMock()
    queue.enqueue.return_value = Ok("accepted")
    manager = IdempotentTaskManager(queue, idempotency)
    with pytest.raises(IdempotencyStoreError, match="outcome is unknown") as error:
        await manager.submit_task("task", {})
    assert "private" not in str(error.value)
    queue.enqueue.assert_awaited_once()
    assert not manager._submission_locks
