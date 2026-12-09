"""Scheduler loop lifecycle under stop, cancellation and duplicate starts."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from quadkit.tasks.scheduling.scheduler import TaskScheduler


@pytest.mark.parametrize(
    "interval", [0, -1, True, "1", float("nan"), float("inf"), 2_147_483_648, 10**500]
)
def test_invalid_interval_fails_before_start(interval):
    """Reject invalid loop settings before any work starts."""
    with pytest.raises(ValueError, match="check_interval"):
        TaskScheduler(check_interval=interval)


@pytest.mark.asyncio
async def test_stop_wakes_idle_loop_and_allows_restart():
    """A stop interrupts the interval wait and a completed loop can restart."""
    scheduler = TaskScheduler(check_interval=1000)
    checked = asyncio.Event()
    scheduler._check_scheduled_jobs = AsyncMock(side_effect=lambda _: checked.set())
    first = asyncio.create_task(scheduler.start_scheduler(AsyncMock()))
    await asyncio.wait_for(checked.wait(), 1)
    await scheduler.stop_scheduler()
    await asyncio.wait_for(first, 1)
    assert scheduler.running is False
    checked.clear()
    second = asyncio.create_task(scheduler.start_scheduler(AsyncMock()))
    await asyncio.wait_for(checked.wait(), 1)
    await scheduler.stop_scheduler()
    await asyncio.wait_for(second, 1)


@pytest.mark.asyncio
async def test_duplicate_start_and_restart_while_stopping_are_rejected():
    """Stopping does not permit a second loop while an old check is in flight."""
    scheduler = TaskScheduler()
    entered, release = asyncio.Event(), asyncio.Event()

    async def block(_):
        entered.set()
        await release.wait()

    scheduler._check_scheduled_jobs = AsyncMock(side_effect=block)
    first = asyncio.create_task(scheduler.start_scheduler(AsyncMock()))
    await asyncio.wait_for(entered.wait(), 1)
    with pytest.raises(RuntimeError, match="already active"):
        await scheduler.start_scheduler(AsyncMock())
    await scheduler.stop_scheduler()
    with pytest.raises(RuntimeError, match="already active"):
        await scheduler.start_scheduler(AsyncMock())
    release.set()
    await asyncio.wait_for(first, 1)
    assert not scheduler.running


@pytest.mark.asyncio
async def test_cancellation_resets_lifecycle_and_propagates():
    """Cancellation does not leave the scheduler permanently marked running."""
    scheduler = TaskScheduler()
    entered = asyncio.Event()

    async def block(_):
        entered.set()
        await asyncio.Event().wait()

    scheduler._check_scheduled_jobs = AsyncMock(side_effect=block)
    loop = asyncio.create_task(scheduler.start_scheduler(AsyncMock()))
    await asyncio.wait_for(entered.wait(), 1)
    loop.cancel()
    with pytest.raises(asyncio.CancelledError):
        await loop
    assert scheduler.running is False
    assert scheduler._loop_active is False
    scheduler._check_scheduled_jobs = AsyncMock(
        side_effect=lambda _: scheduler._stop_event.set()
    )
    # A stop request before the next check exits cleanly.
    loop = asyncio.create_task(scheduler.start_scheduler(AsyncMock()))
    await asyncio.sleep(0)
    await scheduler.stop_scheduler()
    await asyncio.wait_for(loop, 1)


@pytest.mark.asyncio
async def test_stop_during_real_enqueue_advances_once_before_loop_exits():
    """Stopping does not interrupt a queue acceptance already in progress."""
    from quadkit.tasks.backends.memory import MemoryTaskQueue
    from quadkit.tasks.scheduling.persistence import InMemorySchedulerStore
    from quadkit.tasks.scheduling.templates import JobTemplateProtocol

    store = InMemorySchedulerStore()
    scheduler = TaskScheduler(check_interval=1000, store=store)
    await scheduler.schedule_job(JobTemplateProtocol(name="job"), "* * * * *", "job")
    scheduler.scheduled_jobs["job"].next_run = 0
    queue = MemoryTaskQueue()

    async def enqueue(job):
        result = await queue.enqueue(job)
        await scheduler.stop_scheduler()
        return result

    await asyncio.wait_for(scheduler.start_scheduler(enqueue), 2)
    assert (await queue.dequeue()).name == "job"
    assert scheduler.scheduled_jobs["job"].next_run > 0
    assert (await store.load_jobs())["job"].next_run == scheduler.scheduled_jobs[
        "job"
    ].next_run
    assert not scheduler.running


@pytest.mark.asyncio
async def test_failed_schedule_persistence_preserves_local_state():
    """An unacknowledged write does not publish a local schedule change."""
    from quadkit.tasks.scheduling.persistence import InMemorySchedulerStore
    from quadkit.tasks.scheduling.templates import JobTemplateProtocol

    store = InMemorySchedulerStore()
    scheduler = TaskScheduler(store=store)
    await scheduler.schedule_job(JobTemplateProtocol(name="old"), "* * * * *", "same")
    store.save_job = AsyncMock(side_effect=RuntimeError("store unavailable"))
    with pytest.raises(RuntimeError, match="store unavailable"):
        await scheduler.schedule_job(
            JobTemplateProtocol(name="new"), "* * * * *", "same"
        )
    assert scheduler.scheduled_jobs["same"].job_template.name == "old"
    assert (await store.load_jobs())["same"].job_template.name == "old"
    store.delete_job = AsyncMock(side_effect=RuntimeError("store unavailable"))
    with pytest.raises(RuntimeError, match="store unavailable"):
        await scheduler.unschedule_job("same")
    assert "same" in scheduler.scheduled_jobs
    assert "same" in await store.load_jobs()
