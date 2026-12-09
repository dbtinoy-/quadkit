"""Scheduler acknowledgement and restore against the SQLite scheduler store."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from quadkit.contracts.data import QueryResult
from quadkit.result import Err
from quadkit.tasks.backends.memory import MemoryTaskQueue
from quadkit.tasks.exceptions import QueueFullError, TaskDependencyCycleError
from quadkit.tasks.scheduling.persistence import DatabaseSchedulerStore
from quadkit.tasks.scheduling.scheduler import ScheduledJob, TaskScheduler
from quadkit.tasks.scheduling.templates import JobTemplateProtocol


@pytest.mark.integration
async def test_scheduler_rejection_and_acceptance_survive_restore(
    tmp_path: Path,
) -> None:
    """A rejected occurrence remains due; an accepted occurrence is persisted."""
    pytest.importorskip("sqlalchemy")
    pytest.importorskip("aiosqlite")
    from quadkit.sql.providers.sqlite_provider import SQLiteProvider

    db = SQLiteProvider(str(tmp_path / "scheduler.sqlite"))
    await db.connect()
    try:
        store = DatabaseSchedulerStore(db)
        scheduler = TaskScheduler(store=store)
        job_id = await scheduler.schedule_job(
            JobTemplateProtocol(name="cleanup"), "* * * * *", "job"
        )
        job = scheduler.scheduled_jobs[job_id]
        job.next_run = 0
        await store.update_next_run(job_id, 0)

        await scheduler._check_scheduled_jobs(
            AsyncMock(return_value=Err(QueueFullError("full")))
        )
        retry = TaskScheduler(store=DatabaseSchedulerStore(db))
        assert await retry.restore_from_store() == 1
        assert retry.scheduled_jobs[job_id].next_run == 0

        queue = MemoryTaskQueue()
        await retry._check_scheduled_jobs(queue.enqueue)
        advanced = retry.scheduled_jobs[job_id].next_run
        assert advanced > 0
        assert await queue.get_task_count() == 1
        restored = TaskScheduler(store=DatabaseSchedulerStore(db))
        assert await restored.restore_from_store() == 1
        assert restored.scheduled_jobs[job_id].next_run == advanced
        await restored._check_scheduled_jobs(queue.enqueue)
        assert await queue.get_task_count() == 1
    finally:
        await db.disconnect()


@pytest.mark.integration
async def test_restore_can_repeat_accepted_job_after_failed_next_run_write(
    tmp_path: Path,
) -> None:
    """The real persistence boundary is not atomic with queue acceptance."""
    pytest.importorskip("sqlalchemy")
    pytest.importorskip("aiosqlite")
    from quadkit.sql.providers.sqlite_provider import SQLiteProvider

    db = SQLiteProvider(str(tmp_path / "scheduler.sqlite"))
    await db.connect()
    try:
        store = DatabaseSchedulerStore(db)
        scheduler = TaskScheduler(store=store)
        job_id = await scheduler.schedule_job(
            JobTemplateProtocol(name="cleanup"), "* * * * *", "job"
        )
        scheduler.scheduled_jobs[job_id].next_run = 0
        await store.update_next_run(job_id, 0)
        failed_result = QueryResult(
            rows=[],
            row_count=0,
            execution_time=0,
            success=False,
            error_message="private database error",
        )
        queue = MemoryTaskQueue()
        with patch.object(db, "execute", new=AsyncMock(return_value=failed_result)):
            await scheduler._check_scheduled_jobs(queue.enqueue)
        assert scheduler.scheduled_jobs[job_id].next_run > 0
        assert await queue.get_task_count() == 1

        restored = TaskScheduler(store=DatabaseSchedulerStore(db))
        await restored.restore_from_store()
        assert restored.scheduled_jobs[job_id].next_run == 0
        await restored._check_scheduled_jobs(queue.enqueue)
        assert await queue.get_task_count() == 2
    finally:
        await db.disconnect()


@pytest.mark.integration
async def test_restore_rejects_persisted_cycle_without_partial_publication(
    tmp_path: Path,
) -> None:
    """The real SQLite serialization path preserves cycle validation on restore."""
    pytest.importorskip("sqlalchemy")
    pytest.importorskip("aiosqlite")
    from quadkit.sql.providers.sqlite_provider import SQLiteProvider

    db = SQLiteProvider(str(tmp_path / "scheduler.sqlite"))
    await db.connect()
    try:
        store = DatabaseSchedulerStore(db)
        await store.save_job(
            "valid", ScheduledJob(JobTemplateProtocol(name="valid"), "* * * * *", 0)
        )
        await store.save_job(
            "b",
            ScheduledJob(
                JobTemplateProtocol(name="b", depends_on=["a"]), "* * * * *", 0
            ),
        )
        scheduler = TaskScheduler(store=DatabaseSchedulerStore(db))
        scheduler.schedule_job_sync(
            JobTemplateProtocol(name="a", depends_on=["b"]), "* * * * *", "a"
        )
        before = scheduler.scheduled_jobs.copy()
        graph = scheduler._dependency_resolver.get_all()
        with pytest.raises(TaskDependencyCycleError):
            await scheduler.restore_from_store()
        assert scheduler.scheduled_jobs == before
        assert scheduler._dependency_resolver.get_all() == graph
    finally:
        await db.disconnect()
