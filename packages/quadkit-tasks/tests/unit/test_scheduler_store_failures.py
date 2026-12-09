"""Database scheduler store must reject failed structured provider results."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from quadkit.contracts.data import QueryResult
from quadkit.tasks.scheduling.persistence import DatabaseSchedulerStore
from quadkit.tasks.scheduling.scheduler import ScheduledJob
from quadkit.tasks.scheduling.templates import JobTemplateProtocol


class _Provider:
    name = "sqlite"

    def __init__(self) -> None:
        self.execute = AsyncMock()
        self.execute_query = AsyncMock()


def _result(success: bool) -> QueryResult:
    return QueryResult(
        rows=[],
        row_count=0,
        execution_time=0,
        success=success,
        error_message=None if success else "private database error",
    )


async def test_failed_table_creation_is_not_cached() -> None:
    """A failed DDL result raises safely and is retried on the next call."""
    db = _Provider()
    db.execute.side_effect = [_result(False), _result(True), _result(True)]
    store = DatabaseSchedulerStore(db)
    with pytest.raises(
        RuntimeError, match="Scheduler database operation failed"
    ) as caught:
        await store.delete_job("private-id")
    assert "private" not in str(caught.value)
    assert db.execute.await_count == 1
    await store.delete_job("private-id")
    assert db.execute.await_count == 3


@pytest.mark.parametrize("operation", ["save", "load", "update", "delete"])
async def test_failed_query_result_is_not_treated_as_success(operation: str) -> None:
    """A failed read or mutation is not acknowledged as a successful store call."""
    db = _Provider()
    db.execute.side_effect = [_result(True), _result(False)]
    db.execute_query.return_value = _result(False)
    store = DatabaseSchedulerStore(db)
    job = ScheduledJob(JobTemplateProtocol(name="private"), "* * * * *", 0)
    pending = {
        "save": lambda: store.save_job("private-id", job),
        "load": store.load_jobs,
        "update": lambda: store.update_next_run("private-id", 5),
        "delete": lambda: store.delete_job("private-id"),
    }[operation]
    with pytest.raises(
        RuntimeError, match="Scheduler database operation failed"
    ) as caught:
        await pending()
    assert "private" not in str(caught.value)


@pytest.mark.parametrize("operation", ["save", "update", "delete"])
@pytest.mark.parametrize(
    "bad",
    [
        None,
        _result(False),
        QueryResult([], True, 0, True),
        QueryResult([{}], 1, 0, True),
        QueryResult([], 2, 0, True),
    ],
)
async def test_malformed_mutation_ack_is_rejected(operation, bad):
    """Malformed acknowledgements do not silently report success."""
    db = _Provider()
    db.execute.side_effect = [_result(True), bad]
    store = DatabaseSchedulerStore(db)
    job = ScheduledJob(JobTemplateProtocol(name="x"), "* * * * *", 0)
    pending = {
        "save": lambda: store.save_job("x", job),
        "update": lambda: store.update_next_run("x", 10),
        "delete": lambda: store.delete_job("x"),
    }[operation]
    with pytest.raises(RuntimeError, match="Scheduler database operation failed"):
        await pending()


@pytest.mark.parametrize("operation", ["save", "update"])
async def test_zero_affected_write_is_rejected(operation):
    """An apparently successful write of no rows is not an acknowledgement."""
    db = _Provider()
    db.execute.side_effect = [_result(True), _result(True)]
    store = DatabaseSchedulerStore(db)
    job = ScheduledJob(JobTemplateProtocol(name="x"), "* * * * *", 0)
    pending = (
        store.save_job("x", job)
        if operation == "save"
        else store.update_next_run("x", 1)
    )
    with pytest.raises(RuntimeError, match="Scheduler database operation failed"):
        await pending


async def test_unsupported_dialect_is_rejected_before_ddl():
    """Do not issue an SQLite/Postgres upsert in an unsupported dialect."""
    db = _Provider()
    db.name = "mysql"
    with pytest.raises(RuntimeError, match="Unsupported"):
        await DatabaseSchedulerStore(db).load_jobs()
    db.execute.assert_not_awaited()


@pytest.mark.parametrize(
    "bad",
    [
        None,
        _result(False),
        QueryResult([], 1, 0, True),
        QueryResult([None], 1, 0, True),
    ],
)
async def test_malformed_read_is_not_empty_schedule(bad):
    """Malformed provider results cannot appear as an empty persisted schedule."""
    db = _Provider()
    db.execute.return_value = _result(True)
    db.execute_query.return_value = bad
    with pytest.raises(RuntimeError, match="Scheduler database operation failed"):
        await DatabaseSchedulerStore(db).load_jobs()


@pytest.mark.parametrize(
    "schema",
    [
        None,
        QueryResult([], 0, 0, True),
        QueryResult([{"column_type": "real"}], 1, 0, True),
    ],
)
async def test_postgres_schema_check_fails_closed_and_retries(schema):
    """A bad schema result cannot cache successful initialization."""
    db = _Provider()
    db.name = "postgresql"
    db.execute.return_value = _result(True)
    db.execute_query.return_value = schema
    store = DatabaseSchedulerStore(db)
    with pytest.raises(RuntimeError):
        await store.load_jobs()
    assert not store._initialised
    assert db.execute.await_count == 1


async def test_database_logging_failure_cannot_mask_acknowledged_write(monkeypatch):
    """An observer failure does not turn a successful write into an error."""
    from unittest.mock import MagicMock

    logger = MagicMock()
    logger.debug.side_effect = RuntimeError("logging failure")
    monkeypatch.setattr("quadkit.tasks.scheduling.persistence.logger", logger)
    db = _Provider()
    db.execute.side_effect = [_result(True), QueryResult([], 1, 0, True)]
    await DatabaseSchedulerStore(db).save_job(
        "id", ScheduledJob(JobTemplateProtocol(name="x"), "* * * * *", 0)
    )
    logger.debug.assert_called_once_with("scheduler.job_saved")
