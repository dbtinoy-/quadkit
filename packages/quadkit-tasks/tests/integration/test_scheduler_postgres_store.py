"""Real PostgreSQL scheduler persistence with exact next-run precision."""

from __future__ import annotations

import os
from uuid import uuid4

import pytest

from quadkit.result import Ok
from quadkit.tasks.scheduling.persistence import DatabaseSchedulerStore
from quadkit.tasks.scheduling.scheduler import ScheduledJob, TaskScheduler
from quadkit.tasks.scheduling.templates import JobTemplateProtocol


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.skipif(
    not os.environ.get("QUADKIT_TEST_POSTGRES_URL"), reason="PostgreSQL required"
)
async def test_postgres_scheduler_save_update_restore_and_delete():
    """Fresh schema accepts UTC timestamps and preserves sub-minute precision."""
    pytest.importorskip("asyncpg")
    from quadkit.sql.providers.postgres_provider import PostgresProvider

    url = os.environ["QUADKIT_TEST_POSTGRES_URL"]
    writer, reader = PostgresProvider(url), PostgresProvider(url)
    await writer.connect()
    await reader.connect()
    schema = f"scheduler_test_{uuid4().hex}"
    try:
        await writer.execute(f'CREATE SCHEMA "{schema}"')
        await writer.execute(f'SET search_path TO "{schema}"')
        await reader.execute(f'SET search_path TO "{schema}"')
        store = DatabaseSchedulerStore(writer)
        observer = DatabaseSchedulerStore(reader)
        value = 1_800_000_013.125
        await store.save_job(
            "id", ScheduledJob(JobTemplateProtocol(name="cleanup"), "* * * * *", value)
        )
        loaded = (await observer.load_jobs())["id"]
        assert loaded.next_run == value
        await store.update_next_run("id", 1_800_000_033.625)
        assert (await observer.load_jobs())["id"].next_run == 1_800_000_033.625
        scheduler = TaskScheduler(store=observer)
        assert await scheduler.restore_from_store() == 1
        scheduler.scheduled_jobs["id"].next_run = 0

        async def enqueue(job):
            return Ok(job.id)

        await scheduler._check_scheduled_jobs(enqueue)
        assert (await store.load_jobs())["id"].next_run == scheduler.scheduled_jobs[
            "id"
        ].next_run
        await scheduler.unschedule_job("id")
        assert await store.load_jobs() == {}
        await store.save_job(
            "id", ScheduledJob(JobTemplateProtocol(name="private"), "* * * * *", 1)
        )
        await writer.execute(
            "UPDATE scheduled_jobs SET template_json = $1 WHERE job_id = $2",
            ['{"name":"private","kwargs":{"x":1,"x":2}}', "id"],
        )
        with pytest.raises(
            ValueError, match="Invalid persisted scheduler record"
        ) as exc:
            await observer.load_jobs()
        assert "private" not in str(exc.value)
    finally:
        await writer.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        await reader.disconnect()
        await writer.disconnect()


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.skipif(
    not os.environ.get("QUADKIT_TEST_POSTGRES_URL"), reason="PostgreSQL required"
)
async def test_legacy_single_precision_schema_is_rejected_without_writing():
    """Legacy real columns lose timestamp precision and require migration."""
    pytest.importorskip("asyncpg")
    from quadkit.sql.providers.postgres_provider import PostgresProvider

    db = PostgresProvider(os.environ["QUADKIT_TEST_POSTGRES_URL"])
    await db.connect()
    schema = f"scheduler_test_{uuid4().hex}"
    try:
        await db.execute(f'CREATE SCHEMA "{schema}"')
        await db.execute(f'SET search_path TO "{schema}"')
        await db.execute(
            "CREATE TABLE scheduled_jobs (job_id TEXT PRIMARY KEY, cron_expression TEXT NOT NULL, next_run REAL NOT NULL, enabled INTEGER NOT NULL, template_json TEXT NOT NULL, created_at TIMESTAMP NOT NULL, updated_at TIMESTAMP NOT NULL)"
        )
        store = DatabaseSchedulerStore(db)
        with pytest.raises(RuntimeError, match="double precision"):
            await store.save_job(
                "id",
                ScheduledJob(JobTemplateProtocol(name="x"), "* * * * *", 1_800_000_013),
            )
        rows = await db.execute_query("SELECT * FROM scheduled_jobs")
        assert rows.rows == []
        assert store._initialised is False
        await db.execute(
            "ALTER TABLE scheduled_jobs ALTER COLUMN next_run TYPE DOUBLE PRECISION"
        )
        await store.save_job(
            "id",
            ScheduledJob(JobTemplateProtocol(name="x"), "* * * * *", 1_800_000_013.125),
        )
        assert (await store.load_jobs())["id"].next_run == 1_800_000_013.125
    finally:
        await db.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        await db.disconnect()
