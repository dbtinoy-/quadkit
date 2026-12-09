"""Scheduler registration, dependency replacement, and atomic restore."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import pytest

from quadkit.tasks.backends.memory import MemoryTaskQueue
from quadkit.tasks.exceptions import TaskDependencyCycleError
from quadkit.tasks.execution.worker import TaskWorker
from quadkit.tasks.scheduling.dependency_resolver import DependencyResolver
from quadkit.tasks.scheduling.persistence import InMemorySchedulerStore
from quadkit.tasks.scheduling.scheduler import ScheduledJob, TaskScheduler
from quadkit.tasks.scheduling.templates import JobTemplateProtocol


def _job(name: str, *deps: str) -> ScheduledJob:
    return ScheduledJob(
        JobTemplateProtocol(name=name, depends_on=list(deps)), "* * * * *", 0
    )


def _schedule(scheduler: TaskScheduler, name: str, *deps: str) -> str:
    return scheduler.schedule_job_sync(
        JobTemplateProtocol(name=name, depends_on=list(deps)), "* * * * *", name
    )


def test_generated_ids_are_distinct_and_do_not_contain_task_name() -> None:
    """Rapid same-name registrations receive distinct opaque IDs."""
    scheduler = TaskScheduler()
    template = JobTemplateProtocol(name="private-task")
    ids = [scheduler.schedule_job_sync(template, "* * * * *") for _ in range(20)]
    assert len(set(ids)) == 20
    assert len(scheduler.scheduled_jobs) == 20
    assert all("private-task" not in job_id for job_id in ids)


def test_replacement_with_empty_dependencies_clears_old_edges() -> None:
    """Replacing A removes A's old edges before B is allowed to depend on A."""
    scheduler = TaskScheduler()
    _schedule(scheduler, "a", "b")
    _schedule(scheduler, "a")
    _schedule(scheduler, "b", "a")
    assert scheduler._dependency_resolver.get_all() == {"a": [], "b": ["a"]}


def test_rejected_replacement_preserves_job_and_graph() -> None:
    """Failed cycle validation leaves the old definition and all edges intact."""
    scheduler = TaskScheduler()
    _schedule(scheduler, "a", "b")
    _schedule(scheduler, "b")
    previous = scheduler.get_scheduled_job("b")
    graph = scheduler._dependency_resolver.get_all()
    with pytest.raises(TaskDependencyCycleError):
        _schedule(scheduler, "b", "a", "new-placeholder")
    assert scheduler.get_scheduled_job("b") is previous
    assert scheduler._dependency_resolver.get_all() == graph


def test_external_dependency_list_mutation_does_not_change_registered_template() -> (
    None
):
    """The input template's dependency list is copied when registered."""
    scheduler = TaskScheduler()
    template = JobTemplateProtocol(name="a", depends_on=["b"])
    scheduler.schedule_job_sync(template, "* * * * *", "a")
    template.depends_on[:] = ["a"]
    assert scheduler.scheduled_jobs["a"].job_template.depends_on == ["b"]
    assert scheduler._dependency_resolver.get_all()["a"] == ["b"]


@pytest.mark.parametrize("job_id", ["", " ", None, 4])
def test_invalid_explicit_ids_do_not_mutate_registry(job_id: Any) -> None:
    """Invalid explicit IDs fail before registration; None requests a fresh ID."""
    scheduler = TaskScheduler()
    if job_id is None:
        assert scheduler.schedule_job_sync(
            JobTemplateProtocol(name="x"), "* * * * *", job_id
        )
    else:
        with pytest.raises(ValueError, match="Scheduled job ID"):
            scheduler.schedule_job_sync(
                JobTemplateProtocol(name="x"), "* * * * *", job_id
            )
        assert scheduler.scheduled_jobs == {}
        assert scheduler._dependency_resolver.get_all() == {}


@pytest.mark.parametrize("deps", [None, "abc", [""], ["   "], [1], [["x"]]])
def test_invalid_dependency_metadata_does_not_mutate_graph(deps: Any) -> None:
    """Validate invalid metadata before attempting any graph mutation."""
    resolver = DependencyResolver()
    resolver.register("existing", ["a"])
    before = resolver.get_all()
    expected = ValueError if isinstance(deps, list) else TypeError
    with pytest.raises(expected, match="Dependencies"):
        resolver.register("existing", deps)
    assert resolver.get_all() == before


def test_cycle_rollback_removes_new_placeholders() -> None:
    """Failed registration restores the full graph including placeholder nodes."""
    resolver = DependencyResolver()
    resolver.register("a", ["b"])
    before = resolver.get_all()
    with pytest.raises(TaskDependencyCycleError):
        resolver.register("b", ["a", "new"])
    assert resolver.get_all() == before


async def test_dependency_metadata_is_not_a_worker_completion_barrier() -> None:
    """Characterize the built-in queue and worker; a missing predecessor does not block."""
    scheduler = TaskScheduler()
    _schedule(scheduler, "dependent", "unfinished")
    scheduler.scheduled_jobs["dependent"].next_run = 0
    queue = MemoryTaskQueue()
    await scheduler._check_scheduled_jobs(queue.enqueue)
    job = await queue.dequeue()
    assert job is not None
    assert job.depends_on == ["unfinished"]
    ran: list[bool] = []

    async def handler() -> None:
        ran.append(True)

    worker = TaskWorker("test", queue, {"dependent": handler})
    assert (await worker._execute_job(job)).is_ok()
    assert ran == [True]


async def test_restore_cycle_is_atomic_including_existing_jobs() -> None:
    """A bad persisted graph cannot publish even the valid earlier entries."""
    store = InMemorySchedulerStore()
    await store.save_job("valid", _job("valid"))
    await store.save_job("b", _job("b", "a"))
    scheduler = TaskScheduler(store=store)
    _schedule(scheduler, "a", "b")
    jobs = scheduler.scheduled_jobs.copy()
    graph = scheduler._dependency_resolver.get_all()
    with pytest.raises(TaskDependencyCycleError):
        await scheduler.restore_from_store()
    assert scheduler.scheduled_jobs == jobs
    assert scheduler._dependency_resolver.get_all() == graph


async def test_restore_merges_and_rebuilds_edges_for_replaced_jobs() -> None:
    """Restored replacements discard old edges and preserve unrelated jobs."""
    store = InMemorySchedulerStore()
    await store.save_job("a", _job("a"))
    await store.save_job("b", _job("b", "a"))
    scheduler = TaskScheduler(store=store)
    _schedule(scheduler, "a", "b")
    _schedule(scheduler, "other")
    assert await scheduler.restore_from_store() == 2
    assert set(scheduler.scheduled_jobs) == {"a", "b", "other"}
    assert scheduler._dependency_resolver.get_all() == {
        "a": [],
        "other": [],
        "b": ["a"],
    }


async def test_invalid_restored_entry_leaves_local_state_unchanged() -> None:
    """Invalid persisted dependencies reject the whole local restore."""
    store = InMemorySchedulerStore()
    bad = _job("bad")
    bad.job_template.depends_on = [""]
    await store.save_job("valid", _job("valid"))
    await store.save_job("bad", bad)
    scheduler = TaskScheduler(store=store)
    _schedule(scheduler, "local")
    graph = scheduler._dependency_resolver.get_all()
    with pytest.raises(ValueError, match="Dependencies"):
        await scheduler.restore_from_store()
    assert set(scheduler.scheduled_jobs) == {"local"}
    assert scheduler._dependency_resolver.get_all() == graph


async def test_restore_rejects_sync_mutation_while_store_is_loading() -> None:
    """Synchronous registration cannot invalidate a restore in flight."""
    store = InMemorySchedulerStore()
    started, proceed = asyncio.Event(), asyncio.Event()

    async def load() -> dict[str, ScheduledJob]:
        started.set()
        await proceed.wait()
        return {"b": _job("b", "a")}

    store.load_jobs = AsyncMock(side_effect=load)
    scheduler = TaskScheduler(store=store)
    restoring = asyncio.create_task(scheduler.restore_from_store())
    await started.wait()
    with pytest.raises(RuntimeError, match="in progress"):
        _schedule(scheduler, "a", "b")
    proceed.set()
    assert await restoring == 1
    with pytest.raises(TaskDependencyCycleError):
        _schedule(scheduler, "a", "b")
    assert set(scheduler.scheduled_jobs) == {"b"}
    assert scheduler._dependency_resolver.get_all() == {"b": ["a"], "a": []}
