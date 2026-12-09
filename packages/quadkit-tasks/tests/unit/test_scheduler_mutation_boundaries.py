"""Scheduler admission and store writes are serialized within one instance."""

import asyncio
from unittest.mock import MagicMock

import pytest

from quadkit.result import Ok
from quadkit.tasks.exceptions import TaskDependencyCycleError
from quadkit.tasks.scheduling.persistence import InMemorySchedulerStore
from quadkit.tasks.scheduling.scheduler import TaskScheduler
from quadkit.tasks.scheduling.templates import JobTemplateProtocol


def _template(name, deps=None):
    return JobTemplateProtocol(name=name, depends_on=deps or [])


class _PausingStore(InMemorySchedulerStore):
    def __init__(self):
        super().__init__()
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.pause_save = False
        self.pause_update = False
        self.pause_delete = False

    async def save_job(self, job_id, job):
        """Pause the underlying store operation when enabled."""
        if self.pause_save:
            self.entered.set()
            await self.release.wait()
        await super().save_job(job_id, job)

    async def update_next_run(self, job_id, next_run):
        """Pause the underlying store operation when enabled."""
        if self.pause_update:
            self.entered.set()
            await self.release.wait()
        await super().update_next_run(job_id, next_run)

    async def delete_job(self, job_id):
        """Pause the underlying store operation when enabled."""
        if self.pause_delete:
            self.entered.set()
            await self.release.wait()
        await super().delete_job(job_id)


@pytest.mark.asyncio
async def test_queued_replacement_serializes_and_sync_changes_are_rejected():
    """Queued replacement serializes and sync changes are rejected."""
    store = _PausingStore()
    scheduler = TaskScheduler(store=store)
    await scheduler.schedule_job(_template("old"), "* * * * *", "same")
    store.pause_save = True
    first = asyncio.create_task(
        scheduler.schedule_job(_template("first"), "* * * * *", "same")
    )
    await store.entered.wait()
    second = asyncio.create_task(
        scheduler.schedule_job(_template("second"), "* * * * *", "same")
    )
    await asyncio.sleep(0)
    assert scheduler.scheduled_jobs["same"].job_template.name == "old"
    assert (await store.load_jobs())["same"].job_template.name == "old"
    for operation in (
        lambda: scheduler.schedule_job_sync(_template("x"), "* * * * *", "other"),
        lambda: scheduler.unschedule_job_sync("same"),
        lambda: scheduler.enable_job("same"),
        lambda: scheduler.disable_job("same"),
    ):
        with pytest.raises(RuntimeError, match="in progress"):
            operation()
    store.release.set()
    await asyncio.gather(first, second)
    assert scheduler.scheduled_jobs["same"].job_template.name == "second"
    assert (await store.load_jobs())["same"].job_template.name == "second"


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["save", "delete"])
@pytest.mark.parametrize("mode", ["raise", "cancel"])
async def test_failure_after_remote_effect_keeps_old_local_but_remote_is_uncertain(
    operation, mode
):
    """Failure after remote effect keeps old local but remote is uncertain."""

    class AmbiguousStore(InMemorySchedulerStore):
        async def save_job(self, job_id, job):
            await super().save_job(job_id, job)
            if operation == "save" and job.job_template.name == "new":
                if mode == "cancel":
                    raise asyncio.CancelledError
                raise RuntimeError("unknown outcome")

        async def delete_job(self, job_id):
            await super().delete_job(job_id)
            if operation == "delete":
                if mode == "cancel":
                    raise asyncio.CancelledError
                raise RuntimeError("unknown outcome")

    store = AmbiguousStore()
    scheduler = TaskScheduler(store=store)
    await scheduler.schedule_job(_template("old"), "* * * * *", "id")
    old = scheduler.scheduled_jobs["id"]
    graph = scheduler._dependency_resolver.get_all()
    exception = asyncio.CancelledError if mode == "cancel" else RuntimeError
    pending = (
        scheduler.schedule_job(_template("new"), "* * * * *", "id")
        if operation == "save"
        else scheduler.unschedule_job("id")
    )
    with pytest.raises(exception):
        await pending
    assert scheduler.scheduled_jobs["id"] is old
    assert scheduler._dependency_resolver.get_all() == graph
    remote = await store.load_jobs()
    if operation == "save":
        assert remote["id"].job_template.name == "new"
    else:
        assert "id" not in remote
    # The lock was released on all exceptional paths.
    scheduler.disable_job("id")


@pytest.mark.asyncio
async def test_async_schedule_snapshots_before_store_yield():
    """Async schedule snapshots before store yield."""
    store = _PausingStore()
    store.pause_save = True
    scheduler = TaskScheduler(store=store)
    incoming = JobTemplateProtocol(name="x", kwargs={"items": [1]}, depends_on=["dep"])
    pending = asyncio.create_task(scheduler.schedule_job(incoming, "* * * * *", "x"))
    await store.entered.wait()
    incoming.kwargs["items"].append(2)
    incoming.depends_on.append("x")
    store.release.set()
    await pending
    assert scheduler.scheduled_jobs["x"].job_template.kwargs == {"items": [1]}
    assert scheduler.scheduled_jobs["x"].job_template.depends_on == ["dep"]
    assert (await store.load_jobs())["x"].job_template.kwargs == {"items": [1]}


@pytest.mark.asyncio
async def test_cycle_rejected_before_any_store_write():
    """Cycle rejected before any store write."""
    store = InMemorySchedulerStore()
    scheduler = TaskScheduler(store=store)
    await scheduler.schedule_job(_template("a", ["b"]), "* * * * *", "a")
    before = await store.load_jobs()
    with pytest.raises(TaskDependencyCycleError):
        await scheduler.schedule_job(_template("b", ["a"]), "* * * * *", "b")
    assert await store.load_jobs() == before
    assert set(scheduler.scheduled_jobs) == {"a"}


@pytest.mark.asyncio
async def test_next_run_write_cannot_overwrite_a_later_replacement():
    """Next run write cannot overwrite a later replacement."""
    store = _PausingStore()
    scheduler = TaskScheduler(store=store)
    await scheduler.schedule_job(_template("old"), "* * * * *", "id")
    old = scheduler.scheduled_jobs["id"]
    old.next_run = 0
    store.pause_update = True
    check = asyncio.create_task(
        scheduler._check_scheduled_jobs(lambda job: asyncio.sleep(0, result=Ok(job.id)))
    )
    await store.entered.wait()
    replacement = asyncio.create_task(
        scheduler.schedule_job(_template("new"), "0 0 * * *", "id")
    )
    await asyncio.sleep(0)
    assert not replacement.done()
    with pytest.raises(RuntimeError, match="in progress"):
        scheduler.unschedule_job_sync("id")
    store.release.set()
    await asyncio.gather(check, replacement)
    local = scheduler.scheduled_jobs["id"]
    remote = (await store.load_jobs())["id"]
    assert local.job_template.name == remote.job_template.name == "new"
    assert local.next_run == remote.next_run


@pytest.mark.asyncio
async def test_replacement_during_enqueue_skips_stale_advance_and_store_update():
    """Replacement during enqueue skips stale advance and store update."""
    store = InMemorySchedulerStore()
    scheduler = TaskScheduler(store=store)
    await scheduler.schedule_job(_template("old"), "* * * * *", "id")
    old = scheduler.scheduled_jobs["id"]
    old.next_run = 0

    async def enqueue(job):
        """Pause the underlying store operation when enabled."""
        await scheduler.schedule_job(_template("new"), "0 0 * * *", "id")
        return Ok(job.id)

    await asyncio.wait_for(scheduler._check_scheduled_jobs(enqueue), 2)
    local = scheduler.scheduled_jobs["id"]
    assert local.job_template.name == "new"
    assert old.next_run == 0
    assert (await store.load_jobs())["id"].next_run == local.next_run


@pytest.mark.asyncio
async def test_direct_store_reentry_fails_instead_of_deadlocking():
    """Direct store reentry fails instead of deadlocking."""

    class Reentrant(InMemorySchedulerStore):
        async def save_job(self, job_id, job):
            await scheduler.unschedule_job(job_id)

    scheduler = TaskScheduler(store=Reentrant())
    with pytest.raises(RuntimeError, match="Reentrant"):
        await asyncio.wait_for(
            scheduler.schedule_job(_template("x"), "* * * * *", "id"), 1
        )
    assert scheduler.scheduled_jobs == {}


@pytest.mark.asyncio
async def test_logging_failures_do_not_change_success_or_prevent_advancement(
    monkeypatch,
):
    """Logging failures do not change success or prevent advancement."""
    logger = MagicMock()
    logger.info.side_effect = RuntimeError("logger down")
    logger.error.side_effect = RuntimeError("logger down")
    logger.warning.side_effect = RuntimeError("logger down")
    monkeypatch.setattr("quadkit.tasks.scheduling.scheduler.logger", logger)
    store = InMemorySchedulerStore()
    scheduler = TaskScheduler(store=store)
    await scheduler.schedule_job(_template("job"), "* * * * *", "id")
    scheduler.scheduled_jobs["id"].next_run = 0
    await scheduler._check_scheduled_jobs(
        lambda job: asyncio.sleep(0, result=Ok(job.id))
    )
    assert scheduler.scheduled_jobs["id"].next_run > 0
    assert await scheduler.unschedule_job("id") is True


@pytest.mark.asyncio
async def test_dispatch_waits_for_inflight_replacement_before_selecting_occurrence():
    """A not-yet-selected old definition is not enqueued after replacement."""
    store = _PausingStore()
    scheduler = TaskScheduler(store=store)
    await scheduler.schedule_job(_template("old"), "* * * * *", "id")
    scheduler.scheduled_jobs["id"].next_run = 0
    store.pause_save = True
    replacement = asyncio.create_task(
        scheduler.schedule_job(_template("new"), "* * * * *", "id")
    )
    await store.entered.wait()
    calls = []

    async def enqueue(job):
        calls.append(job.name)
        return Ok(job.id)

    checking = asyncio.create_task(scheduler._check_scheduled_jobs(enqueue))
    await asyncio.sleep(0)
    assert not checking.done()
    assert calls == []
    store.release.set()
    await asyncio.gather(replacement, checking)
    assert calls == []
    assert scheduler.scheduled_jobs["id"].job_template.name == "new"


@pytest.mark.asyncio
async def test_cancellation_while_waiting_for_mutation_does_not_disrupt_owner():
    """Cancelling a waiter cannot release the lock held by a store operation."""
    store = _PausingStore()
    store.pause_save = True
    scheduler = TaskScheduler(store=store)
    first = asyncio.create_task(
        scheduler.schedule_job(_template("a"), "* * * * *", "a")
    )
    await store.entered.wait()
    second = asyncio.create_task(
        scheduler.schedule_job(_template("b"), "* * * * *", "b")
    )
    await asyncio.sleep(0)
    second.cancel()
    with pytest.raises(asyncio.CancelledError):
        await second
    with pytest.raises(RuntimeError, match="in progress"):
        scheduler.schedule_job_sync(_template("c"), "* * * * *", "c")
    store.release.set()
    await first
    assert set(scheduler.scheduled_jobs) == {"a"}
    assert set(await store.load_jobs()) == {"a"}


@pytest.mark.asyncio
async def test_queued_schedule_revalidates_against_prior_completed_change():
    """A queued proposal cannot publish a cycle created by the earlier write."""
    store = _PausingStore()
    scheduler = TaskScheduler(store=store)
    await scheduler.schedule_job(_template("a"), "* * * * *", "a")
    await scheduler.schedule_job(_template("b"), "* * * * *", "b")
    store.pause_save = True
    first = asyncio.create_task(
        scheduler.schedule_job(_template("a", ["b"]), "* * * * *", "a")
    )
    await store.entered.wait()
    second = asyncio.create_task(
        scheduler.schedule_job(_template("b", ["a"]), "* * * * *", "b")
    )
    await asyncio.sleep(0)
    store.release.set()
    await first
    with pytest.raises(TaskDependencyCycleError):
        await second
    assert scheduler.scheduled_jobs["b"].job_template.depends_on == []
    assert (await store.load_jobs())["b"].job_template.depends_on == []
