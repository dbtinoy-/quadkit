"""Real SQL scheduler enablement, restart and uncertain write outcomes."""

# ruff: noqa: D103

import asyncio
import os
from uuid import uuid4

import pytest
import pytest_asyncio

from quadkit.result import Ok
from quadkit.tasks.scheduling.persistence import DatabaseSchedulerStore
from quadkit.tasks.scheduling.scheduler import TaskScheduler
from quadkit.tasks.scheduling.templates import JobTemplateProtocol

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest_asyncio.fixture(params=["sqlite", "postgres"])
async def providers(request, tmp_path):
    if request.param == "postgres":
        url = os.environ.get("QUADKIT_TEST_POSTGRES_URL")
        if not url:
            pytest.skip("QUADKIT_TEST_POSTGRES_URL is required")
        pytest.importorskip("asyncpg")
        from quadkit.sql.providers.postgres_provider import PostgresProvider

        writer, reader = PostgresProvider(url), PostgresProvider(url)
    else:
        pytest.importorskip("sqlalchemy")
        pytest.importorskip("aiosqlite")
        from quadkit.sql.providers.sqlite_provider import SQLiteProvider

        path = str(tmp_path / "schedule.sqlite")
        writer, reader = SQLiteProvider(path), SQLiteProvider(path)
    await writer.connect()
    await reader.connect()
    schema = None
    if request.param == "postgres":
        schema = f"scheduler_toggle_{uuid4().hex}"
        await writer.execute(f'CREATE SCHEMA "{schema}"')
        await writer.execute(f'SET search_path TO "{schema}"')
        await reader.execute(f'SET search_path TO "{schema}"')
    try:
        yield writer, reader
    finally:
        if schema:
            await writer.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        await reader.disconnect()
        await writer.disconnect()


async def test_toggle_survives_independent_store_restart(providers):
    writer, reader = providers
    scheduler = TaskScheduler(store=DatabaseSchedulerStore(writer))
    await scheduler.schedule_job(JobTemplateProtocol(name="job"), "* * * * *", "id")
    assert await scheduler.set_job_enabled("id", False)
    restored = TaskScheduler(store=DatabaseSchedulerStore(reader))
    assert await restored.restore_from_store() == 1
    assert not restored.scheduled_jobs["id"].enabled
    assert await scheduler.set_job_enabled("id", True)
    restarted = TaskScheduler(store=DatabaseSchedulerStore(reader))
    assert await restarted.restore_from_store() == 1
    assert restarted.scheduled_jobs["id"].enabled


@pytest.mark.parametrize("mode", ["raise", "cancel"])
async def test_toggle_commit_can_precede_error_or_cancellation(providers, mode):
    writer, reader = providers
    committed = asyncio.Event()

    class AmbiguousStore(DatabaseSchedulerStore):
        fail = False

        async def save_job(self, job_id, job):
            await super().save_job(job_id, job)
            if self.fail:
                if mode == "cancel":
                    committed.set()
                    await asyncio.Event().wait()
                raise RuntimeError("lost response")

    store = AmbiguousStore(writer)
    scheduler = TaskScheduler(store=store)
    await scheduler.schedule_job(JobTemplateProtocol(name="job"), "* * * * *", "id")
    store.fail = True
    pending = asyncio.create_task(scheduler.set_job_enabled("id", False))
    if mode == "cancel":
        await asyncio.wait_for(committed.wait(), 2)
        pending.cancel()
    with pytest.raises(asyncio.CancelledError if mode == "cancel" else RuntimeError):
        await pending
    assert scheduler.scheduled_jobs["id"].enabled is True
    assert (await DatabaseSchedulerStore(reader).load_jobs())["id"].enabled is False
    await scheduler.restore_from_store()
    assert scheduler.scheduled_jobs["id"].enabled is False


async def test_inflight_acceptance_advances_even_if_disabled(providers):
    writer, reader = providers
    scheduler = TaskScheduler(store=DatabaseSchedulerStore(writer))
    await scheduler.schedule_job(JobTemplateProtocol(name="job"), "* * * * *", "id")
    scheduler.scheduled_jobs["id"].next_run = 0

    async def callback(job):
        assert await scheduler.set_job_enabled("id", False)
        return Ok(job.id)

    await scheduler._check_scheduled_jobs(callback)
    loaded = (await DatabaseSchedulerStore(reader).load_jobs())["id"]
    assert loaded.enabled is False
    assert loaded.next_run == scheduler.scheduled_jobs["id"].next_run
    assert loaded.next_run > 0
