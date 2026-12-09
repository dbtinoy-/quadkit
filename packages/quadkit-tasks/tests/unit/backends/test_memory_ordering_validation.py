"""Ordering key validation and safe requeue for the in-memory task queue."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import MagicMock

import pytest

from quadkit.tasks.backends.memory import MemoryTaskQueue
from quadkit.tasks.exceptions import TaskValidationError
from quadkit.tasks.execution.worker import TaskWorker
from quadkit.tasks.models.job import JobProtocol
from quadkit.tasks.types import Priority


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("priority", True),
        ("priority", 1.5),
        ("priority", float("nan")),
        ("priority", float("inf")),
        ("priority", "private"),
        ("priority", None),
        ("created_at", True),
        ("created_at", float("nan")),
        ("created_at", float("inf")),
        ("created_at", -float("inf")),
        ("created_at", "private"),
        ("scheduled_at", False),
        ("scheduled_at", float("nan")),
        ("scheduled_at", float("inf")),
        ("scheduled_at", -float("inf")),
        ("scheduled_at", "private"),
    ],
)
async def test_invalid_ordering_keys_reject_before_insertion(
    field: str,
    value: Any,
) -> None:
    """An invalid key neither alters the heap nor reserves the job ID."""
    queue = MemoryTaskQueue()
    assert (
        await queue.enqueue(JobProtocol(id="existing", name="work", created_at=1))
    ).is_ok()
    job = JobProtocol(id="bad", name="work", created_at=2)
    setattr(job, field, value)
    result = await queue.enqueue(job)
    assert isinstance(result.unwrap_err(), TaskValidationError)
    assert "private" not in str(result.unwrap_err())
    assert await queue.get_task_count() == 1
    assert await queue.get_job("bad") is None
    assert (
        await queue.enqueue(JobProtocol(id="bad", name="work", created_at=2))
    ).is_ok()
    first = await queue.dequeue()
    second = await queue.dequeue()
    assert first is not None
    assert second is not None
    assert first.id == "existing"
    assert second.id == "bad"


class _HostileInt(int):
    def __neg__(self) -> int:
        """Fail if queue negates the subclass directly."""
        raise AssertionError("custom negation invoked")

    def __lt__(self, other: Any) -> bool:
        """Fail if queue compares the subclass directly."""
        raise AssertionError("custom comparison invoked")

    def __gt__(self, other: Any) -> bool:
        """Fail if queue compares the subclass directly."""
        raise AssertionError("custom comparison invoked")


class _HostileFloat(float):
    def __lt__(self, other: Any) -> bool:
        """Fail if queue compares the subclass directly."""
        raise AssertionError("custom comparison invoked")

    def __gt__(self, other: Any) -> bool:
        """Fail if queue compares the subclass directly."""
        raise AssertionError("custom comparison invoked")


async def test_integer_enums_signed_priorities_and_numeric_subclasses() -> None:
    """Valid priorities retain ordering without calling custom numeric operators."""
    queue = MemoryTaskQueue()
    jobs = [
        JobProtocol(id="low", name="work", priority=-5, created_at=0),
        JobProtocol(id="normal", name="work", priority=Priority.NORMAL, created_at=0),
        JobProtocol(
            id="high",
            name="work",
            priority=_HostileInt(10),
            created_at=_HostileFloat(0),
            scheduled_at=_HostileInt(0),
        ),
    ]
    for job in jobs:
        assert (await queue.enqueue(job)).is_ok()
    for expected in ("high", "normal", "low"):
        delivered = await queue.dequeue()
        assert delivered is not None
        assert delivered.id == expected
        await queue.ack(expected)


async def test_none_and_nonpositive_schedule_fallbacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing creation means zero; nonpositive schedule uses creation time."""
    monkeypatch.setattr("quadkit.tasks.backends.memory.time.time", lambda: 100.0)
    queue = MemoryTaskQueue()
    unknown = JobProtocol(id="unknown", name="work")
    unknown.created_at = None  # type: ignore[assignment]
    for job in (
        unknown,
        JobProtocol(id="zero", name="work", created_at=99, scheduled_at=0),
        JobProtocol(id="negative", name="work", created_at=99, scheduled_at=-5),
        JobProtocol(id="future", name="work", created_at=200, scheduled_at=0),
        JobProtocol(id="override", name="work", created_at=200, scheduled_at=50),
    ):
        assert (await queue.enqueue(job)).is_ok()
    for expected in ("unknown", "zero", "negative", "override"):
        job = await queue.dequeue()
        assert job is not None
        assert job.id == expected
    assert await queue.dequeue() is None


async def test_bad_inflight_schedule_cannot_lose_delivery_on_requeue() -> None:
    """Invalid schedule raises before settlement and remains repairable in flight."""
    queue = MemoryTaskQueue()
    assert (
        await queue.enqueue(JobProtocol(id="id", name="work", created_at=0))
    ).is_ok()
    delivery = await queue.dequeue()
    assert delivery is not None
    delivery.scheduled_at = float("nan")
    with pytest.raises(TaskValidationError, match="scheduled_at"):
        await queue.nack("id")
    assert await queue.get_task_count() == 0
    assert await queue.get_job("id") is not None
    assert (await queue.enqueue(JobProtocol(id="id", name="other"))).is_err()
    delivery.scheduled_at = 0
    await queue.nack("id")
    redelivery = await queue.dequeue()
    assert redelivery is not None
    assert redelivery is not delivery
    assert redelivery.id == "id"
    await queue.ack("id")


async def test_worker_cancellation_preserves_invalid_inflight_delivery() -> None:
    """Failed worker requeue logs safely and leaves the cancelled delivery in flight."""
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
    running = asyncio.create_task(worker._process_delivery(delivery))
    await asyncio.wait_for(entered.wait(), 2)
    delivery.scheduled_at = float("nan")
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    worker.logger.error.assert_called_once_with(
        "worker_requeue_failed", error_type="TaskValidationError"
    )
    assert await queue.get_task_count() == 0
    assert await queue.get_job("id") is not None
    delivery.scheduled_at = 0
    await queue.nack("id")
    assert (await queue.dequeue()).id == "id"


async def test_discard_allows_invalid_inflight_schedule() -> None:
    """An unrepairable delivery can be explicitly discarded."""
    queue = MemoryTaskQueue()
    assert (await queue.enqueue(JobProtocol(id="id", name="work"))).is_ok()
    delivery = await queue.dequeue()
    assert delivery is not None
    delivery.scheduled_at = float("inf")
    await queue.nack("id", requeue=False)
    assert await queue.get_job("id") is None
    assert (await queue.enqueue(JobProtocol(id="id", name="work"))).is_ok()


async def test_invalid_pending_schedule_restores_scanned_entries() -> None:
    """Dequeue fails closed and preserves entries if direct queue access corrupts one."""
    queue = MemoryTaskQueue()
    assert (
        await queue.enqueue(JobProtocol(id="id", name="work", priority=5, created_at=0))
    ).is_ok()
    delivery = await queue.dequeue()
    assert delivery is not None
    await queue.nack("id")
    assert (
        await queue.enqueue(
            JobProtocol(
                id="future",
                name="work",
                priority=10,
                created_at=0,
                scheduled_at=9999999999,
            )
        )
    ).is_ok()
    # Direct mutation of queue internals is unsupported, but should not lose data.
    pending = next(entry[4] for entry in queue.tasks if entry[3] == "id")
    pending.scheduled_at = float("nan")
    with pytest.raises(TaskValidationError, match="scheduled_at"):
        await queue.dequeue()
    assert await queue.get_task_count() == 2
    assert await queue.get_job("future") is not None
    assert await queue.get_job("id") is not None
    pending.scheduled_at = 0
    again = await queue.dequeue()
    assert again is not None
    assert again.id == "id"
    assert await queue.get_task_count() == 1
