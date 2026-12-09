"""Scheduled dispatch must not advance without a queue acknowledgement."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.result import Err, Ok
from quadkit.tasks.exceptions import QueueFullError
from quadkit.tasks.scheduling.persistence import InMemorySchedulerStore
import quadkit.tasks.scheduling.scheduler as scheduler_module
from quadkit.tasks.scheduling.scheduler import TaskScheduler
from quadkit.tasks.scheduling.templates import JobTemplateProtocol


def _due(scheduler: TaskScheduler, job_id: str) -> Any:
    scheduler.schedule_job_sync(JobTemplateProtocol(name=job_id), "* * * * *", job_id)
    job = scheduler.get_scheduled_job(job_id)
    assert job is not None
    job.next_run = 0
    return job


@pytest.mark.parametrize(
    "outcome", [Err(QueueFullError("private")), None, "id", Ok(""), Ok("  "), Ok(None)]
)
async def test_unacknowledged_dispatch_remains_due_and_isolated(
    outcome: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failures stay due while an independent acknowledged job advances."""
    store = InMemorySchedulerStore()
    scheduler = TaskScheduler(store=store)
    failed = _due(scheduler, "failed")
    succeeded = _due(scheduler, "succeeded")
    store.update_next_run = AsyncMock(wraps=store.update_next_run)
    logger = MagicMock()
    monkeypatch.setattr(scheduler_module, "logger", logger)

    async def enqueue(job: Any) -> Any:
        return outcome if job.name == "failed" else Ok("queue-id")

    await scheduler._check_scheduled_jobs(enqueue)

    assert failed.next_run == 0
    assert succeeded.next_run > 0
    store.update_next_run.assert_awaited_once_with("succeeded", succeeded.next_run)
    assert "private" not in repr(logger.mock_calls)
    logger.info.assert_called_once_with("scheduler.job_enqueued")
    if isinstance(outcome, Err):
        logger.warning.assert_called_once_with("scheduler_job_rejected")
    else:
        logger.error.assert_called_once()


async def test_rejected_job_retries_on_next_check() -> None:
    """A rejected occurrence is retried on a later check."""
    scheduler = TaskScheduler()
    job = _due(scheduler, "retry")
    enqueue = AsyncMock(side_effect=[Err(QueueFullError("full")), Ok("accepted")])
    await scheduler._check_scheduled_jobs(enqueue)
    assert job.next_run == 0
    await scheduler._check_scheduled_jobs(enqueue)
    assert job.next_run > 0
    assert enqueue.await_count == 2


async def test_exception_after_acceptance_can_duplicate_on_retry() -> None:
    """A callback exception cannot tell us whether the queue accepted work."""
    scheduler = TaskScheduler()
    job = _due(scheduler, "job")
    accepted: list[str] = []

    async def enqueue(task: Any) -> Any:
        accepted.append(task.id)
        if len(accepted) == 1:
            raise ConnectionError("unknown outcome")
        return Ok(task.id)

    await scheduler._check_scheduled_jobs(enqueue)
    assert job.next_run == 0
    await scheduler._check_scheduled_jobs(enqueue)
    assert len(accepted) == 2
    assert accepted[0] != accepted[1]


async def test_template_failure_does_not_starve_other_jobs() -> None:
    """Template errors are isolated to the failing occurrence."""
    scheduler = TaskScheduler()
    failed = _due(scheduler, "failed")
    succeeded = _due(scheduler, "succeeded")
    failed.job_template.create_job = MagicMock(side_effect=RuntimeError("private"))
    enqueue = AsyncMock(return_value=Ok("id"))
    await scheduler._check_scheduled_jobs(enqueue)
    assert failed.next_run == 0
    assert succeeded.next_run > 0
    assert enqueue.await_count == 1


async def test_checks_on_one_scheduler_are_serialized() -> None:
    """Overlapping checks on the same scheduler cannot enqueue the same due job."""
    scheduler = TaskScheduler()
    _due(scheduler, "job")
    entered, release = asyncio.Event(), asyncio.Event()

    async def enqueue(job: Any) -> Any:
        entered.set()
        await release.wait()
        return Ok(job.id)

    callback = AsyncMock(side_effect=enqueue)
    first = asyncio.create_task(scheduler._check_scheduled_jobs(callback))
    await entered.wait()
    second = asyncio.create_task(scheduler._check_scheduled_jobs(callback))
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(first, second)
    assert callback.await_count == 1


@pytest.mark.parametrize("replace", [False, True])
async def test_removed_or_replaced_job_is_not_updated_after_enqueue(
    replace: bool,
) -> None:
    """An in-flight enqueue cannot advance a removed or replaced entry."""
    store = InMemorySchedulerStore()
    store.update_next_run = AsyncMock(wraps=store.update_next_run)
    scheduler = TaskScheduler(store=store)
    old = _due(scheduler, "job")

    async def enqueue(job: Any) -> Any:
        scheduler.unschedule_job_sync("job")
        if replace:
            _due(scheduler, "job")
        return Ok(job.id)

    await scheduler._check_scheduled_jobs(enqueue)
    assert old.next_run == 0
    if replace:
        assert scheduler.scheduled_jobs["job"].next_run == 0
    store.update_next_run.assert_not_awaited()


async def test_cancellation_propagates_and_does_not_advance() -> None:
    """Cancellation propagates and releases the local check lock."""
    scheduler = TaskScheduler()
    job = _due(scheduler, "job")
    entered = asyncio.Event()

    async def enqueue(_job: Any) -> Any:
        entered.set()
        await asyncio.Event().wait()

    check = asyncio.create_task(scheduler._check_scheduled_jobs(enqueue))
    await entered.wait()
    check.cancel()
    with pytest.raises(asyncio.CancelledError):
        await check
    assert job.next_run == 0
    # Cancellation releases the instance lock.
    await scheduler._check_scheduled_jobs(AsyncMock(return_value=Ok("id")))
    assert job.next_run > 0


async def test_persist_failure_keeps_local_advance_after_acceptance() -> None:
    """A failed persistence update does not immediately retry accepted work locally."""
    store = InMemorySchedulerStore()
    store.update_next_run = AsyncMock(side_effect=RuntimeError("private"))
    scheduler = TaskScheduler(store=store)
    job = _due(scheduler, "job")
    enqueue = AsyncMock(return_value=Ok("id"))
    await scheduler._check_scheduled_jobs(enqueue)
    assert job.next_run > 0
    await scheduler._check_scheduled_jobs(enqueue)
    assert enqueue.await_count == 1
