"""Reject corrupt or lossy schedules before writing or publishing state."""

import math
from unittest.mock import AsyncMock

import pytest

from quadkit.contracts.data import QueryResult
from quadkit.tasks.scheduling.persistence import (
    DatabaseSchedulerStore,
    InMemorySchedulerStore,
)
from quadkit.tasks.scheduling.scheduler import ScheduledJob, TaskScheduler
from quadkit.tasks.scheduling.templates import JobTemplateProtocol


def _job():
    return ScheduledJob(JobTemplateProtocol(name="worker"), "* * * * *", 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "defect",
    [
        "job",
        "cron",
        "nan",
        "infinite",
        "bool_time",
        "enabled",
        "name",
        "args",
        "kwargs",
        "priority",
        "retries",
        "timeout",
    ],
)
async def test_corrupt_restore_rejects_whole_batch(defect):
    """No valid sibling or invalid entry is published on restore failure."""
    store = InMemorySchedulerStore()
    good, bad = _job(), _job()
    if defect == "job":
        bad = object()
    elif defect == "cron":
        bad.cron_expression = "private invalid cron"
    elif defect == "nan":
        bad.next_run = math.nan
    elif defect == "infinite":
        bad.next_run = math.inf
    elif defect == "bool_time":
        bad.next_run = True
    elif defect == "enabled":
        bad.enabled = "yes"
    elif defect == "name":
        bad.job_template.name = " "
    elif defect == "args":
        bad.job_template.args = [1]
    elif defect == "kwargs":
        bad.job_template.kwargs = {1: "bad"}
    elif defect == "priority":
        bad.job_template.priority = True
    elif defect == "retries":
        bad.job_template.max_retries = -1
    else:
        bad.job_template.timeout = float("nan")
    store.load_jobs = AsyncMock(return_value={"valid": good, "bad": bad})
    scheduler = TaskScheduler(store=store)
    scheduler.schedule_job_sync(JobTemplateProtocol(name="local"), "* * * * *", "local")
    old = scheduler.scheduled_jobs.copy()
    graph = scheduler._dependency_resolver.get_all()
    with pytest.raises((TypeError, ValueError)) as exc:
        await scheduler.restore_from_store()
    assert "private invalid cron" not in str(exc.value)
    assert scheduler.scheduled_jobs == old
    assert scheduler._dependency_resolver.get_all() == graph


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("name", ""),
        ("priority", True),
        ("max_retries", -1),
        ("timeout", float("inf")),
        ("kwargs", {1: "secret"}),
    ],
)
async def test_invalid_template_rejected_before_store(field, value):
    """Reject malformed template fields before any store call."""
    store = InMemorySchedulerStore()
    store.save_job = AsyncMock()
    template = JobTemplateProtocol(name="worker")
    setattr(template, field, value)
    with pytest.raises(ValueError, match="Invalid scheduled"):
        await TaskScheduler(store=store).schedule_job(template, "* * * * *", "id")
    store.save_job.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "value", [object(), (1, 2), {1: "private"}, float("nan"), b"private"]
)
async def test_sql_store_refuses_lossy_template_before_ddl(value):
    """Unsupported payloads fail before initialization or writes."""
    provider = type("Provider", (), {"name": "sqlite"})()
    provider.execute = AsyncMock()
    job = _job()
    job.job_template.kwargs = {"value": value}
    with pytest.raises(
        ValueError, match="Invalid scheduled job for persistence"
    ) as exc:
        await DatabaseSchedulerStore(provider).save_job("id", job)
    assert "private" not in str(exc.value)
    provider.execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_json",
    [
        '{"name":"worker","kwargs":{"x":1,"x":2}}',
        '{"name":"worker","kwargs":{"x":NaN}}',
        '{"name":"worker","args":"not-list"}',
        '{"name":"worker","kwargs":{"x":1e999}}',
    ],
)
async def test_sql_store_redacts_corrupt_row(bad_json):
    """Bad JSON is not coerced or leaked in the raised error."""
    provider = type("Provider", (), {"name": "sqlite"})()
    provider.execute = AsyncMock(return_value=QueryResult([], 0, 0, True))
    row = {
        "job_id": "id",
        "cron_expression": "* * * * *",
        "next_run": 0,
        "enabled": 1,
        "template_json": bad_json,
    }
    provider.execute_query = AsyncMock(return_value=QueryResult([row], 1, 0, True))
    with pytest.raises(ValueError, match="Invalid persisted scheduler record") as exc:
        await DatabaseSchedulerStore(provider).load_jobs()
    assert bad_json not in str(exc.value)
    assert exc.value.__suppress_context__


@pytest.mark.asyncio
async def test_priority_enum_is_valid_and_persists_as_its_integer_value():
    """Built-in scheduled-task priority enums remain supported."""
    from quadkit.tasks.scheduling.persistence import (
        _template_from_json,
        _template_to_json,
    )
    from quadkit.tasks.types import Priority

    template = JobTemplateProtocol(name="worker", priority=Priority.HIGH)
    scheduler = TaskScheduler()
    scheduler.schedule_job_sync(template, "* * * * *", "id")
    restored = _template_from_json(_template_to_json(template))
    assert restored.priority == int(Priority.HIGH)


@pytest.mark.asyncio
async def test_restore_detaches_custom_store_results():
    """Later mutation of a custom store's returned objects does not change the scheduler."""
    job = _job()
    store = InMemorySchedulerStore()
    store.load_jobs = AsyncMock(return_value={"id": job})
    scheduler = TaskScheduler(store=store)
    assert await scheduler.restore_from_store() == 1
    job.job_template.kwargs["private"] = True
    job.next_run = 77
    assert scheduler.scheduled_jobs["id"].job_template.kwargs == {}
    assert scheduler.scheduled_jobs["id"].next_run == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [True, math.nan, math.inf, "5", 10**500])
async def test_invalid_next_run_fails_before_initialization(invalid):
    """A malformed update cannot execute DDL or mutate stored data."""
    provider = type("Provider", (), {"name": "sqlite"})()
    provider.execute = AsyncMock()
    with pytest.raises(ValueError, match="Invalid scheduled job next run"):
        await DatabaseSchedulerStore(provider).update_next_run("id", invalid)
    provider.execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("job_id", ""),
        ("cron_expression", "invalid secret"),
        ("next_run", math.nan),
        ("next_run", True),
        ("enabled", 2),
        ("enabled", "0"),
    ],
)
async def test_sql_store_rejects_invalid_row_fields(field, value):
    """Corrupt fields cannot silently disable or mis-schedule a restored job."""
    provider = type("Provider", (), {"name": "sqlite"})()
    provider.execute = AsyncMock(return_value=QueryResult([], 0, 0, True))
    row = {
        "job_id": "id",
        "cron_expression": "* * * * *",
        "next_run": 0,
        "enabled": 1,
        "template_json": '{"name":"worker"}',
    }
    row[field] = value
    provider.execute_query = AsyncMock(return_value=QueryResult([row], 1, 0, True))
    with pytest.raises(ValueError, match="Invalid persisted scheduler record") as exc:
        await DatabaseSchedulerStore(provider).load_jobs()
    assert "secret" not in str(exc.value)


@pytest.mark.asyncio
async def test_duplicate_provider_rows_are_rejected():
    """An untrustworthy provider cannot silently overwrite one persisted ID."""
    provider = type("Provider", (), {"name": "sqlite"})()
    provider.execute = AsyncMock(return_value=QueryResult([], 0, 0, True))
    row = {
        "job_id": "id",
        "cron_expression": "* * * * *",
        "next_run": 0,
        "enabled": 1,
        "template_json": '{"name":"worker"}',
    }
    provider.execute_query = AsyncMock(
        return_value=QueryResult([row, row.copy()], 2, 0, True)
    )
    with pytest.raises(ValueError, match="Invalid persisted scheduler record"):
        await DatabaseSchedulerStore(provider).load_jobs()
