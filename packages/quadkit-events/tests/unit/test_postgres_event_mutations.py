"""PostgreSQL stream maintenance acknowledges and serializes mutations."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from quadkit.contracts.data.sql.database import DeleteResult, QueryResult
from quadkit.events.exceptions import EventStoreError
from quadkit.events.stores import PostgresEventStore, PostgresEventStoreConfig


class Provider:
    def __init__(self) -> None:
        self.actions: list[str] = []
        self.in_transaction = False
        self.rolled_back = False
        self.lock_response: Any = QueryResult([{"locked": None}], 1, 0.0, True)
        self.count_response: Any = QueryResult([{"count": 2}], 1, 0.0, True)
        self.delete_response: Any = DeleteResult(2, 0.0, True)
        self.deleted_args: Any = None

    @asynccontextmanager
    async def transaction(self):
        self.actions.append("begin")
        self.in_transaction = True
        try:
            yield
        except BaseException:
            self.rolled_back = True
            raise
        finally:
            self.in_transaction = False
            self.actions.append("end")

    async def execute(self, sql: str, params: Any) -> Any:
        assert self.in_transaction
        assert "pg_advisory_xact_lock" in sql
        self.actions.append("lock")
        return self.lock_response

    async def execute_query(self, sql: str, params: Any) -> Any:
        assert self.in_transaction
        self.actions.append("count")
        return self.count_response

    async def execute_delete(self, table: str, where: str, params: Any) -> Any:
        assert self.in_transaction
        self.actions.append("delete")
        self.deleted_args = (table, where, params)
        if isinstance(self.delete_response, BaseException):
            raise self.delete_response
        return self.delete_response


def setup() -> tuple[Provider, PostgresEventStore]:
    provider = Provider()
    store = PostgresEventStore(
        PostgresEventStoreConfig(events_table="events"), provider
    )
    return provider, store


async def mutate(store: PostgresEventStore, operation: str) -> int:
    if operation == "compact":
        return await store.compact("stream", 3)
    return await store.delete_stream("stream")


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["compact", "delete"])
@pytest.mark.parametrize("count", [0, 1, 2])
async def test_acknowledged_mutations_use_validated_raw_table(
    operation: str, count: int
) -> None:
    provider, store = setup()
    provider.count_response = QueryResult([{"count": count}], 1, 0.0, True)
    provider.delete_response = DeleteResult(count, 0.0, True)
    store.config.events_table = "later_mutation"
    assert await mutate(store, operation) == count
    assert provider.actions == ["begin", "lock", "count", "delete", "end"]
    table, where, args = provider.deleted_args
    assert table == "events"
    assert "stream_id = $1" in where
    assert args == (["stream", 3] if operation == "compact" else ["stream"])
    assert not provider.rolled_back


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["compact", "delete"])
@pytest.mark.parametrize(
    "response",
    [
        None,
        SimpleNamespace(success=True, affected_rows=2),
        DeleteResult(2, 0.0, False, "secret"),
        DeleteResult(2, 0.0, 1),
        DeleteResult(True, 0.0, True),
        DeleteResult(2.0, 0.0, True),
        DeleteResult(-1, 0.0, True),
        DeleteResult(1, 0.0, True),
        DeleteResult(3, 0.0, True),
    ],
)
async def test_failed_or_inconsistent_delete_ack_rolls_back(
    operation: str, response: Any
) -> None:
    provider, store = setup()
    provider.delete_response = response
    with pytest.raises(EventStoreError) as caught:
        await mutate(store, operation)
    assert "secret" not in str(caught.value)
    assert provider.rolled_back
    assert provider.actions == ["begin", "lock", "count", "delete", "end"]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["compact", "delete"])
@pytest.mark.parametrize("phase", ["lock", "count"])
async def test_bad_precondition_never_issues_delete(operation: str, phase: str) -> None:
    provider, store = setup()
    if phase == "lock":
        provider.lock_response = QueryResult([], 0, 0.0, False, "secret")
    else:
        provider.count_response = QueryResult([], 0, 0.0, False, "secret")
    with pytest.raises(EventStoreError) as caught:
        await mutate(store, operation)
    assert "secret" not in str(caught.value)
    assert provider.rolled_back
    assert "delete" not in provider.actions


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["compact", "delete"])
async def test_cancellation_during_delete_propagates_and_rolls_back(
    operation: str,
) -> None:
    provider, store = setup()
    provider.delete_response = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await mutate(store, operation)
    assert provider.rolled_back


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [-1, True, 1.0, None, "3"])
async def test_invalid_compaction_bound_fails_before_transaction(invalid: Any) -> None:
    provider, store = setup()
    with pytest.raises(ValueError, match="up_to_version"):
        await store.compact("stream", invalid)
    assert provider.actions == []
