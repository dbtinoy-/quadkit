"""PostgreSQL query failures must not appear to be empty event histories."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from quadkit.contracts.core import HealthStatus
from quadkit.contracts.data.sql.database import QueryResult
from quadkit.events.exceptions import EventStoreError
from quadkit.events.stores import PostgresEventStore, PostgresEventStoreConfig


class Provider:
    def __init__(self, response: Any) -> None:
        self.execute_query = AsyncMock(return_value=response)
        self.is_connected = AsyncMock(return_value=True)


def make_store(response: Any) -> tuple[Provider, PostgresEventStore]:
    provider = Provider(response)
    return provider, PostgresEventStore(PostgresEventStoreConfig(), provider)


async def run_operation(store: PostgresEventStore, operation: str) -> Any:
    if operation == "read":
        return await store.read("stream")
    if operation == "ids":
        return await store.get_stream_ids()
    if operation == "all":
        return [event async for event in store.stream_all()]
    if operation == "partition":
        return [
            event async for event in store.stream_all(partition=0, total_partitions=2)
        ]
    if operation == "type_stream":
        return [event async for event in store.stream_by_type(["Order"])]
    if operation == "find":
        return await store.find_by_type("Order")
    if operation == "stored":
        return await store.get_stored_events_since()
    if operation == "count":
        return await store.get_events_count()
    return await store.get_events_count("stream")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation",
    [
        "read",
        "ids",
        "all",
        "partition",
        "type_stream",
        "find",
        "stored",
        "count",
        "stream_count",
    ],
)
@pytest.mark.parametrize(
    "response",
    [
        None,
        SimpleNamespace(success=True, rows=[], row_count=0),
        QueryResult([], 0, 0.0, False, "secret database detail"),
        QueryResult([{"private": "data"}], 1, 0.0, False, "secret database detail"),
        QueryResult([], 0, 0.0, 1),
        QueryResult(None, 0, 0.0, True),
        QueryResult(["bad row"], 1, 0.0, True),
        QueryResult([], False, 0.0, True),
        QueryResult([], 1, 0.0, True),
    ],
)
async def test_bad_queries_raise_without_returning_partial_rows(
    operation: str, response: Any
) -> None:
    _, store = make_store(response)
    with pytest.raises(EventStoreError) as caught:
        await run_operation(store, operation)
    assert "secret" not in str(caught.value)
    assert "private" not in str(caught.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rows",
    [
        [],
        [{}],
        [{"count": None}],
        [{"count": -1}],
        [{"count": True}],
        [{"count": "1"}],
        [{"count": 1.0}],
        [{"count": 1}, {"count": 2}],
    ],
)
async def test_malformed_count_raises(rows: list[dict[str, Any]]) -> None:
    _, store = make_store(QueryResult(rows, len(rows), 0.0, True))
    with pytest.raises(EventStoreError, match="count PostgreSQL"):
        await store.get_events_count()


@pytest.mark.asyncio
async def test_empty_stream_id_is_not_an_unscoped_count() -> None:
    provider, store = make_store(QueryResult([{"count": 2}], 1, 0.0, True))
    assert await store.get_events_count("") == 2
    sql, args = provider.execute_query.await_args.args
    assert "WHERE stream_id = $1" in sql
    assert args == [""]


@pytest.mark.asyncio
@pytest.mark.parametrize("row", [{}, {"stream_id": None}, {"stream_id": 1}])
async def test_invalid_stream_ids_raise(row: dict[str, Any]) -> None:
    _, store = make_store(QueryResult([row], 1, 0.0, True))
    with pytest.raises(EventStoreError, match="stream IDs"):
        await store.get_stream_ids()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs",
    [
        {"batch_size": 0},
        {"batch_size": True},
        {"batch_size": 1.0},
        {"from_position": True},
        {"partition": 0},
        {"total_partitions": 1},
        {"partition": 1, "total_partitions": 1},
        {"partition": True, "total_partitions": 1},
    ],
)
async def test_invalid_stream_parameters_fail_before_query(
    kwargs: dict[str, Any],
) -> None:
    provider, store = make_store(QueryResult([], 0, 0.0, True))
    with pytest.raises(ValueError, match=r"from_position|batch_size|partition"):
        _ = [event async for event in store.stream_all(**kwargs)]
    provider.execute_query.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sequences", [[1, 1], [2, 1], [0], [True], [1.0], [None], [1, 2, 3]]
)
async def test_invalid_page_cursor_raises_before_yield(sequences: list[Any]) -> None:
    rows = [{"global_sequence": seq} for seq in sequences]
    _, store = make_store(QueryResult(rows, len(rows), 0.0, True))
    store._deserialize_event = lambda row: row
    iterator = store.stream_all(batch_size=2)
    with pytest.raises(EventStoreError, match="stream page"):
        await anext(iterator)


@pytest.mark.asyncio
async def test_later_page_failure_can_follow_successful_yield() -> None:
    provider, store = make_store(None)
    store._deserialize_event = lambda _row: SimpleNamespace(sequence_number=99)
    provider.execute_query.side_effect = [
        QueryResult([{"global_sequence": 1}], 1, 0.0, True),
        QueryResult([{"global_sequence": 1}], 1, 0.0, True),
    ]
    iterator = store.stream_all(batch_size=1)
    assert (await anext(iterator)).sequence_number == 1
    with pytest.raises(EventStoreError, match="stream page"):
        await anext(iterator)
    assert provider.execute_query.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_at", ["probe", "count"])
async def test_health_check_rejects_failed_queries(failed_at: str) -> None:
    provider, store = make_store(None)
    good_probe = QueryResult([{"ok": 1}], 1, 0.0, True)
    failure = QueryResult([], 0, 0.0, False, "secret")
    provider.execute_query.side_effect = (
        [failure] if failed_at == "probe" else [good_probe, failure]
    )
    result = await store.health_check()
    assert result.status is HealthStatus.UNHEALTHY
    assert result.error == "EventStoreError"
    assert "secret" not in str(result.to_dict())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation", ["read", "all", "type_stream", "stored", "count", "health"]
)
async def test_query_cancellation_propagates(operation: str) -> None:
    provider, store = make_store(None)
    provider.execute_query.side_effect = asyncio.CancelledError()

    async def perform() -> Any:
        if operation == "health":
            return await store.health_check()
        return await run_operation(store, operation)

    with pytest.raises(asyncio.CancelledError):
        await perform()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rows",
    [[], [{}], [{"ok": True}], [{"ok": 0}], [{"ok": "1"}], [{"ok": 1}, {"ok": 1}]],
)
async def test_health_check_rejects_malformed_probe(rows: list[dict[str, Any]]) -> None:
    provider, store = make_store(QueryResult(rows, len(rows), 0.0, True))
    result = await store.health_check()
    assert result.status is HealthStatus.UNHEALTHY
    assert result.error == "EventStoreError"
    provider.execute_query.assert_awaited_once()
