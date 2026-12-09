"""Memory task delivery ordering and identity regressions."""

from __future__ import annotations

import asyncio
import time

import pytest

from quadkit.tasks.backends.memory import MemoryTaskQueue
from quadkit.tasks.exceptions import DuplicateTaskError, TaskValidationError
from quadkit.tasks.models.job import JobProtocol


async def test_same_timestamp_jobs_are_delivered_fifo_without_object_comparison() -> (
    None
):
    """Same timestamp jobs are delivered fifo without object comparison."""
    queue = MemoryTaskQueue()
    timestamp = time.time() - 10
    jobs = [
        JobProtocol(id=str(i), name="work", priority=5, created_at=timestamp)
        for i in range(10)
    ]
    for job in jobs:
        assert (await queue.enqueue(job)).is_ok()
    for job in jobs:
        delivered = await queue.dequeue()
        assert delivered is not None
        assert delivered.id == job.id
        await queue.ack(delivered.id)


async def test_future_high_priority_jobs_do_not_block_available_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Future high priority jobs do not block available work."""
    monkeypatch.setattr("quadkit.tasks.backends.memory.time.time", lambda: 100.0)
    queue = MemoryTaskQueue()
    for job in [
        JobProtocol(
            id="later-a", name="work", priority=10, created_at=1, scheduled_at=200
        ),
        JobProtocol(
            id="later-b", name="work", priority=5, created_at=1, scheduled_at=150
        ),
        JobProtocol(id="now-a", name="work", priority=3, created_at=2),
        JobProtocol(id="now-b", name="work", priority=3, created_at=1),
    ]:
        assert (await queue.enqueue(job)).is_ok()
    for expected in ["now-b", "now-a"]:
        job = await queue.dequeue()
        assert job is not None
        assert job.id == expected
    assert await queue.dequeue() is None
    assert await queue.get_task_count() == 2
    monkeypatch.setattr("quadkit.tasks.backends.memory.time.time", lambda: 200.0)
    assert (await queue.dequeue()).id == "later-a"
    assert (await queue.dequeue()).id == "later-b"


async def test_duplicate_ids_rejected_while_pending_and_in_flight() -> None:
    """Duplicate ids rejected while pending and in flight."""
    queue = MemoryTaskQueue()
    job = JobProtocol(id="same", name="first")
    results = await asyncio.gather(*(queue.enqueue(job) for _ in range(10)))
    assert sum(result.is_ok() for result in results) == 1
    assert all(
        isinstance(result.unwrap_err(), DuplicateTaskError)
        for result in results
        if result.is_err()
    )
    assert (await queue.dequeue()).id == "same"
    duplicate = await queue.enqueue(JobProtocol(id="same", name="second"))
    assert isinstance(duplicate.unwrap_err(), DuplicateTaskError)
    await queue.nack("same", requeue=True)
    assert (await queue.enqueue(job)).is_err()
    assert (await queue.dequeue()).id == "same"
    await queue.ack("same")
    assert (await queue.enqueue(job)).is_ok()


@pytest.mark.parametrize(
    "action", ["delete_pending", "delete_flight", "nack_discard", "clear"]
)
async def test_discard_releases_id(action: str) -> None:
    """Discard releases id."""
    queue = MemoryTaskQueue()
    job = JobProtocol(id="same", name="work")
    assert (await queue.enqueue(job)).is_ok()
    if action in {"delete_flight", "nack_discard"}:
        assert await queue.dequeue() is not None
    if action.startswith("delete"):
        assert await queue.delete_job("same")
    elif action == "nack_discard":
        await queue.nack("same", requeue=False)
    else:
        await queue.clear()
    assert (await queue.enqueue(job)).is_ok()


async def test_id_snapshot_and_nonempty_validation() -> None:
    """Id snapshot and nonempty validation."""
    queue = MemoryTaskQueue()
    job = JobProtocol(id="id", name="work", kwargs={"nested": []})
    assert (await queue.enqueue(job)).is_ok()
    job.id = "changed"
    peek = await queue.get_job("id")
    assert peek is not None
    peek.id = "other"
    received = await queue.dequeue()
    assert received is not None
    assert received.id == "id"
    received.id = "mutated"
    await queue.nack("id")
    retried = await queue.dequeue()
    assert retried is not None
    assert retried.id == "id"
    await queue.ack("id")
    job.id = "  "
    assert isinstance((await queue.enqueue(job)).unwrap_err(), TaskValidationError)


async def test_enqueue_returns_original_id_if_caller_mutates_during_hook() -> None:
    """An awaited hook cannot change the ID that the queue accepted."""
    queue = MemoryTaskQueue()
    entered = asyncio.Event()
    resume = asyncio.Event()

    class Hooks:
        async def call_action(self, _name: str, *, payload: object) -> None:
            entered.set()
            await resume.wait()

    queue.set_hook_registry(Hooks())
    job = JobProtocol(id="original", name="work")
    pending = asyncio.create_task(queue.enqueue(job))
    await asyncio.wait_for(entered.wait(), 2)
    job.id = "changed"
    resume.set()
    assert (await pending).unwrap() == "original"
    delivered = await queue.dequeue()
    assert delivered is not None
    assert delivered.id == "original"
