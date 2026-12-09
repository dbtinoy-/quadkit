"""Durable scheduler enablement and in-flight occurrence boundaries."""

# ruff: noqa: D103

import asyncio
from unittest.mock import AsyncMock

import pytest

from quadkit.result import Err, Ok
from quadkit.tasks.exceptions import QueueFullError
from quadkit.tasks.scheduling.persistence import InMemorySchedulerStore
from quadkit.tasks.scheduling.scheduler import TaskScheduler
from quadkit.tasks.scheduling.templates import JobTemplateProtocol

pytestmark = pytest.mark.asyncio


async def setup():
    store = InMemorySchedulerStore()
    scheduler = TaskScheduler(store=store)
    await scheduler.schedule_job(JobTemplateProtocol(name="job"), "* * * * *", "id")
    return scheduler, store


async def test_enabled_state_survives_restart_and_noop_rewrites():
    scheduler, store = await setup()
    original = scheduler.scheduled_jobs["id"]
    assert await scheduler.set_job_enabled("missing", False) is False
    assert await scheduler.set_job_enabled("id", False) is True
    assert scheduler.scheduled_jobs["id"] is original
    assert original.enabled is False
    restarted = TaskScheduler(store=store)
    assert await restarted.restore_from_store() == 1
    assert restarted.scheduled_jobs["id"].enabled is False
    # Always write, even if local state matches: it may have diverged from store.
    scheduler.enable_job("id")
    assert (await store.load_jobs())["id"].enabled is False
    assert await scheduler.set_job_enabled("id", True) is True
    restarted = TaskScheduler(store=store)
    await restarted.restore_from_store()
    assert restarted.scheduled_jobs["id"].enabled is True


async def test_without_store_and_sync_methods_remain_local():
    scheduler = TaskScheduler()
    scheduler.schedule_job_sync(JobTemplateProtocol(name="job"), "* * * * *", "id")
    assert await scheduler.set_job_enabled("id", False)
    assert scheduler.scheduled_jobs["id"].enabled is False
    assert scheduler.enable_job("id")
    assert scheduler.disable_job("id")


@pytest.mark.parametrize(
    ("job_id", "enabled"),
    [("", True), (" ", True), (None, True), ("id", 1), ("id", None)],
)
async def test_invalid_arguments_fail_before_store_access(job_id, enabled):
    scheduler, store = await setup()
    store.save_job = AsyncMock(wraps=store.save_job)
    with pytest.raises(ValueError, match=r"enabled|job ID"):
        await scheduler.set_job_enabled(job_id, enabled)
    store.save_job.assert_not_awaited()


@pytest.mark.parametrize("mode", ["before", "after", "cancel", "bad_ack"])
async def test_failed_or_ambiguous_write_keeps_local_state(mode):
    scheduler, store = await setup()
    original = store.save_job

    async def failed(job_id, job):
        if mode != "before":
            await original(job_id, job)
        if mode == "cancel":
            raise asyncio.CancelledError
        if mode == "bad_ack":
            return False
        raise RuntimeError("store failed")

    store.save_job = failed
    with pytest.raises(asyncio.CancelledError if mode == "cancel" else RuntimeError):
        await scheduler.set_job_enabled("id", False)
    assert scheduler.scheduled_jobs["id"].enabled is True
    assert (await store.load_jobs())["id"].enabled is (mode == "before")
    store.save_job = original
    # Explicit restore is needed after reconciling ambiguous outcomes.
    await scheduler.restore_from_store()
    assert scheduler.scheduled_jobs["id"].enabled is (mode == "before")


async def test_concurrent_enable_disable_serialize_and_waiting_dispatch_observes_disable():
    scheduler, store = await setup()
    scheduler.scheduled_jobs["id"].next_run = 0
    entered, release = asyncio.Event(), asyncio.Event()
    original = store.save_job

    async def blocked(job_id, job):
        if not job.enabled:
            entered.set()
            await release.wait()
        await original(job_id, job)

    store.save_job = blocked
    disabling = asyncio.create_task(scheduler.set_job_enabled("id", False))
    await asyncio.wait_for(entered.wait(), 1)
    enqueue = AsyncMock(return_value=Ok("accepted"))
    checking = asyncio.create_task(scheduler._check_scheduled_jobs(enqueue))
    await asyncio.sleep(0)
    assert not checking.done()
    with pytest.raises(RuntimeError, match="in progress"):
        scheduler.enable_job("id")
    release.set()
    assert await disabling is True
    await checking
    enqueue.assert_not_awaited()
    assert (await store.load_jobs())["id"].enabled is False
    assert await scheduler.set_job_enabled("id", True)
    await scheduler._check_scheduled_jobs(enqueue)
    enqueue.assert_awaited_once()


@pytest.mark.parametrize("accepted", [True, False])
async def test_disable_during_enqueue_preserves_outcome_and_next_run(accepted):
    scheduler, store = await setup()
    original = scheduler.scheduled_jobs["id"]
    original.next_run = 0

    async def enqueue(job):
        assert await scheduler.set_job_enabled("id", False)
        return Ok(job.id) if accepted else Err(QueueFullError("full"))

    await scheduler._check_scheduled_jobs(enqueue)
    saved = (await store.load_jobs())["id"]
    assert scheduler.scheduled_jobs["id"] is original
    assert not original.enabled
    assert not saved.enabled
    if accepted:
        assert original.next_run > 0
        assert saved.next_run == original.next_run
    else:
        assert original.next_run == saved.next_run == 0


async def test_queued_toggle_resolves_against_replacement():
    scheduler, store = await setup()
    entered, release = asyncio.Event(), asyncio.Event()
    original = store.save_job

    async def delayed(job_id, job):
        if job.job_template.name == "replacement":
            entered.set()
            await release.wait()
        await original(job_id, job)

    store.save_job = delayed
    replacing = asyncio.create_task(
        scheduler.schedule_job(
            JobTemplateProtocol(name="replacement"), "* * * * *", "id"
        )
    )
    await asyncio.wait_for(entered.wait(), 1)
    toggle = asyncio.create_task(scheduler.set_job_enabled("id", False))
    await asyncio.sleep(0)
    assert not toggle.done()
    release.set()
    await replacing
    assert await toggle
    assert scheduler.scheduled_jobs["id"].job_template.name == "replacement"
    saved = (await store.load_jobs())["id"]
    assert saved.job_template.name == "replacement"
    assert saved.enabled is False


async def test_opposing_toggles_serialize_and_waiter_can_be_cancelled():
    scheduler, store = await setup()
    entered, release = asyncio.Event(), asyncio.Event()
    original = store.save_job

    async def block(job_id, job):
        if not job.enabled:
            entered.set()
            await release.wait()
        await original(job_id, job)

    store.save_job = block
    first = asyncio.create_task(scheduler.set_job_enabled("id", False))
    await asyncio.wait_for(entered.wait(), 1)
    cancelled = asyncio.create_task(scheduler.set_job_enabled("id", True))
    await asyncio.sleep(0)
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    last = asyncio.create_task(scheduler.set_job_enabled("id", True))
    await asyncio.sleep(0)
    assert not last.done()
    release.set()
    assert await first
    assert await last
    assert scheduler.scheduled_jobs["id"].enabled is True
    assert (await store.load_jobs())["id"].enabled is True


async def test_store_receives_detached_snapshot_and_reentry_is_rejected():
    scheduler, store = await setup()
    scheduler.scheduled_jobs["id"].job_template.kwargs["items"] = [1]
    original = store.save_job

    async def store_write(job_id, job):
        with pytest.raises(RuntimeError, match="Reentrant"):
            await scheduler.set_job_enabled("id", True)
        job.job_template.kwargs["items"].append(2)
        await original(job_id, job)

    store.save_job = store_write
    assert await scheduler.set_job_enabled("id", False)
    assert scheduler.scheduled_jobs["id"].job_template.kwargs == {"items": [1]}
    # A dishonest or mutating adapter can still persist the wrong value.
    assert (await store.load_jobs())["id"].job_template.kwargs == {"items": [1, 2]}


async def test_invalid_current_schedule_fails_without_saving():
    scheduler, store = await setup()
    scheduler.scheduled_jobs["id"].next_run = float("nan")
    store.save_job = AsyncMock(wraps=store.save_job)
    with pytest.raises(ValueError, match="next run"):
        await scheduler.set_job_enabled("id", False)
    store.save_job.assert_not_awaited()
    assert scheduler.scheduled_jobs["id"].enabled is True
