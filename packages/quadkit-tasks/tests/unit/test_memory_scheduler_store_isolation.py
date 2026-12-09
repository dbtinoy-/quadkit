"""The memory scheduler store must not share mutable state with its users."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from quadkit.result import Ok
from quadkit.tasks.scheduling.persistence import InMemorySchedulerStore
from quadkit.tasks.scheduling.scheduler import ScheduledJob, TaskScheduler
from quadkit.tasks.scheduling.templates import JobTemplateProtocol


def _job() -> ScheduledJob:
    return ScheduledJob(
        JobTemplateProtocol(
            name="job", args=([1],), kwargs={"nested": [2]}, depends_on=["a"]
        ),
        "* * * * *",
        10,
    )


async def test_save_and_load_copy_nested_job_values() -> None:
    """Save input and returned snapshots are detached, including nested payloads."""
    store = InMemorySchedulerStore()
    original = _job()
    await store.save_job("id", original)
    original.next_run = 20
    original.job_template.args[0].append(9)
    original.job_template.kwargs["nested"].append(9)
    original.job_template.depends_on.append("b")

    first = (await store.load_jobs())["id"]
    assert first.next_run == 10
    assert first.job_template.args == ([1],)
    assert first.job_template.kwargs == {"nested": [2]}
    assert first.job_template.depends_on == ["a"]
    first.job_template.kwargs["nested"].append(3)
    first.enabled = False
    second = (await store.load_jobs())["id"]
    assert second.enabled is True
    assert second.job_template.kwargs == {"nested": [2]}
    await store.update_next_run("id", 30)
    assert first.next_run == 10
    assert (await store.load_jobs())["id"].next_run == 30


async def test_failed_copy_does_not_overwrite_saved_record() -> None:
    """A deepcopy error cannot partially replace an existing definition."""

    class Uncopyable:
        def __deepcopy__(self, _memo: object) -> object:
            raise ValueError("copy failed")

    store = InMemorySchedulerStore()
    await store.save_job("id", _job())
    replacement = _job()
    replacement.job_template.kwargs["nested"] = Uncopyable()
    with pytest.raises(ValueError, match="copy failed"):
        await store.save_job("id", replacement)
    assert (await store.load_jobs())["id"].job_template.kwargs == {"nested": [2]}


async def test_failed_next_run_write_does_not_mutate_saved_state() -> None:
    """A failed write leaves persisted state due even though local state advances."""
    store = InMemorySchedulerStore()
    scheduler = TaskScheduler(store=store)
    job_id = await scheduler.schedule_job(
        JobTemplateProtocol(name="job"), "* * * * *", "id"
    )
    scheduler.scheduled_jobs[job_id].next_run = 0
    await store.update_next_run(job_id, 0)
    store.update_next_run = AsyncMock(side_effect=ConnectionError("failure"))
    await scheduler._check_scheduled_jobs(AsyncMock(return_value=Ok("accepted")))
    assert scheduler.scheduled_jobs[job_id].next_run > 0
    restored = TaskScheduler(store=store)
    await restored.restore_from_store()
    assert restored.scheduled_jobs[job_id].next_run == 0
