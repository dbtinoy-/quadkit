"""Actual SQLite writes can succeed before a reported failure or cancellation."""

from __future__ import annotations

import asyncio

import pytest

from quadkit.result import Ok
from quadkit.tasks.scheduling.persistence import DatabaseSchedulerStore
from quadkit.tasks.scheduling.scheduler import TaskScheduler
from quadkit.tasks.scheduling.templates import JobTemplateProtocol


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["save", "delete"])
@pytest.mark.parametrize("mode", ["raise", "cancel"])
async def test_remote_effect_can_precede_failed_local_publication(
    tmp_path, operation, mode
):
    """Two actual SQLite connections reveal the uncertain-outcome boundary."""
    pytest.importorskip("sqlalchemy")
    pytest.importorskip("aiosqlite")
    from quadkit.sql.providers.sqlite_provider import SQLiteProvider

    committed = asyncio.Event()

    class AmbiguousStore(DatabaseSchedulerStore):
        fail = False

        async def save_job(self, job_id, job):
            await super().save_job(job_id, job)
            if self.fail and operation == "save":
                if mode == "cancel":
                    committed.set()
                    await asyncio.Event().wait()
                raise RuntimeError("lost response")

        async def delete_job(self, job_id):
            await super().delete_job(job_id)
            if self.fail and operation == "delete":
                if mode == "cancel":
                    committed.set()
                    await asyncio.Event().wait()
                raise RuntimeError("lost response")

    path = str(tmp_path / "schedules.sqlite")
    writer, reader = SQLiteProvider(path), SQLiteProvider(path)
    await writer.connect()
    await reader.connect()
    try:
        store = AmbiguousStore(writer)
        observer = DatabaseSchedulerStore(reader)
        scheduler = TaskScheduler(store=store)
        await scheduler.schedule_job(JobTemplateProtocol(name="old"), "* * * * *", "id")
        store.fail = True
        pending = (
            scheduler.schedule_job(JobTemplateProtocol(name="new"), "* * * * *", "id")
            if operation == "save"
            else scheduler.unschedule_job("id")
        )
        task = asyncio.create_task(pending)
        if mode == "cancel":
            await asyncio.wait_for(committed.wait(), 2)
            task.cancel()
        with pytest.raises(
            asyncio.CancelledError if mode == "cancel" else RuntimeError
        ):
            await task
        assert scheduler.scheduled_jobs["id"].job_template.name == "old"
        loaded = await observer.load_jobs()
        if operation == "save":
            assert loaded["id"].job_template.name == "new"
        else:
            assert "id" not in loaded
    finally:
        await reader.disconnect()
        await writer.disconnect()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_later_schedule_cannot_be_overwritten_by_older_next_run_write(tmp_path):
    """An accepted old occurrence's delayed DB update precedes replacement."""
    pytest.importorskip("sqlalchemy")
    pytest.importorskip("aiosqlite")
    from quadkit.sql.providers.sqlite_provider import SQLiteProvider

    class DelayedStore(DatabaseSchedulerStore):
        def __init__(self, provider):
            super().__init__(provider)
            self.entered = asyncio.Event()
            self.release = asyncio.Event()

        async def update_next_run(self, job_id, next_run):
            self.entered.set()
            await self.release.wait()
            await super().update_next_run(job_id, next_run)

    path = str(tmp_path / "schedules.sqlite")
    writer, reader = SQLiteProvider(path), SQLiteProvider(path)
    await writer.connect()
    await reader.connect()
    try:
        store = DelayedStore(writer)
        scheduler = TaskScheduler(store=store)
        await scheduler.schedule_job(JobTemplateProtocol(name="old"), "* * * * *", "id")
        scheduler.scheduled_jobs["id"].next_run = 0
        check = asyncio.create_task(
            scheduler._check_scheduled_jobs(
                lambda job: asyncio.sleep(0, result=Ok(job.id))
            )
        )
        await store.entered.wait()
        replacement = asyncio.create_task(
            scheduler.schedule_job(JobTemplateProtocol(name="new"), "0 0 * * *", "id")
        )
        await asyncio.sleep(0)
        assert not replacement.done()
        store.release.set()
        await asyncio.gather(check, replacement)
        local = scheduler.scheduled_jobs["id"]
        remote = (await DatabaseSchedulerStore(reader).load_jobs())["id"]
        assert local.job_template.name == remote.job_template.name == "new"
        assert local.cron_expression == remote.cron_expression == "0 0 * * *"
        assert local.next_run == remote.next_run
    finally:
        await reader.disconnect()
        await writer.disconnect()
