"""SQLite scheduler payload and restore boundaries using real provider writes."""

import asyncio

import pytest

from quadkit.tasks.scheduling.persistence import DatabaseSchedulerStore
from quadkit.tasks.scheduling.scheduler import ScheduledJob, TaskScheduler
from quadkit.tasks.scheduling.templates import JobTemplateProtocol


@pytest.mark.integration
@pytest.mark.asyncio
async def test_scheduler_payload_is_snapshotted_before_database_initialization(
    tmp_path,
):
    """The database and restored job retain the pre-await JSON snapshot."""
    pytest.importorskip("aiosqlite")
    from quadkit.sql.providers.sqlite_provider import SQLiteProvider

    db = SQLiteProvider(str(tmp_path / "schedule.db"))
    await db.connect()
    entered, release = asyncio.Event(), asyncio.Event()

    class DelayedProvider:
        name = "sqlite"

        async def execute(self, sql, params=None):
            if sql.strip().startswith("CREATE"):
                entered.set()
                await release.wait()
            return await db.execute(sql, params)

        async def execute_query(self, sql, params=None):
            return await db.execute_query(sql, params)

    try:
        store = DatabaseSchedulerStore(DelayedProvider())
        job = ScheduledJob(
            JobTemplateProtocol(name="work", args=([1],), kwargs={"x": [2]}),
            "* * * * *",
            17,
        )
        save = asyncio.create_task(store.save_job("id", job))
        await entered.wait()
        job.job_template.args[0].append(9)
        job.job_template.kwargs["x"].append(9)
        job.next_run = 99
        release.set()
        await save
        loaded = (await DatabaseSchedulerStore(db).load_jobs())["id"]
        assert loaded.job_template.args == ([1],)
        assert loaded.job_template.kwargs == {"x": [2]}
        assert loaded.next_run == 17
    finally:
        await db.disconnect()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_corrupt_sqlite_record_does_not_partially_restore(tmp_path):
    """A duplicate JSON key blocks the whole restore without leaking its content."""
    pytest.importorskip("aiosqlite")
    from quadkit.sql.providers.sqlite_provider import SQLiteProvider

    db = SQLiteProvider(str(tmp_path / "schedule.db"))
    await db.connect()
    try:
        store = DatabaseSchedulerStore(db)
        await store.save_job(
            "good", ScheduledJob(JobTemplateProtocol(name="good"), "* * * * *", 1)
        )
        await store.save_job(
            "bad", ScheduledJob(JobTemplateProtocol(name="bad"), "* * * * *", 1)
        )
        raw = '{"name":"private", "kwargs":{"secret":1,"secret":2}}'
        await db.execute(
            "UPDATE scheduled_jobs SET template_json = ? WHERE job_id = ?", [raw, "bad"]
        )
        scheduler = TaskScheduler(store=store)
        scheduler.schedule_job_sync(
            JobTemplateProtocol(name="local"), "* * * * *", "local"
        )
        with pytest.raises(
            ValueError, match="Invalid persisted scheduler record"
        ) as exc:
            await scheduler.restore_from_store()
        assert "private" not in str(exc.value)
        assert set(scheduler.scheduled_jobs) == {"local"}
        assert (
            await db.execute_query("SELECT COUNT(*) AS n FROM scheduled_jobs")
        ).rows[0]["n"] == 2
    finally:
        await db.disconnect()
