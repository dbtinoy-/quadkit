"""PostgreSQL stream cursors must reflect the database row, not event payloads."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock

import pytest

from quadkit.contracts.data.sql.database import QueryResult
from quadkit.contracts.domain import DomainEvent
from quadkit.events.exceptions import EventStoreError
from quadkit.events.stores import PostgresEventStore, PostgresEventStoreConfig


@dataclass(frozen=True, kw_only=True)
class Example(DomainEvent):
    value: int = 0


class Provider:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.execute_query = AsyncMock(
            side_effect=[
                QueryResult(rows, len(rows), 0.0, True),
                QueryResult([], 0, 0.0, True),
            ]
        )


def store_with_rows(rows: list[dict[str, Any]]) -> PostgresEventStore:
    return PostgresEventStore(PostgresEventStoreConfig(), Provider(rows))


async def events(store: PostgresEventStore, mode: str) -> list[Any]:
    if mode == "all":
        return [e async for e in store.stream_all()]
    return [e async for e in store.stream_by_type(["Example"])]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["all", "type"])
async def test_cursor_is_stamped_after_upcast_on_independent_copies(mode: str) -> None:
    shared = Example(value=5, sequence_number=999)
    store = store_with_rows([{"global_sequence": 3}, {"global_sequence": 7}])
    store._deserialize_event = lambda _row: shared

    class Registry:
        async def get_latest_version(self, event_type: str) -> int:
            return 2

    class Evolution:
        registry = Registry()

        async def migrate_event(self, event: Any, latest: int) -> Any:
            return shared

    store._schema_evolution = Evolution()
    result = await events(store, mode)
    assert [e.sequence_number for e in result] == [3, 7]
    assert all(e is not shared for e in result)
    assert result[0] is not result[1]
    assert shared.sequence_number == 999
    assert [e.value for e in result] == [5, 5]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["all", "type"])
@pytest.mark.parametrize("behavior", ["same", "raises", "unstampable", "changes"])
async def test_invalid_copy_cannot_leak_uncheckpointable_event(
    mode: str, behavior: str
) -> None:
    class Shared:
        sequence_number = 77

        def __copy__(self):
            if behavior == "same":
                return self
            if behavior == "raises":
                raise RuntimeError("secret serializer detail")
            if behavior == "unstampable":
                return object()
            return Altered()

    class Altered:
        @property
        def sequence_number(self) -> int:
            return 77

    shared = Shared()
    store = store_with_rows([{"global_sequence": 1}])
    store._deserialize_event = lambda _row: shared
    with pytest.raises(
        EventStoreError, match="attach PostgreSQL event stream position"
    ) as caught:
        await events(store, mode)
    assert "secret" not in str(caught.value)
    assert shared.sequence_number == 77


@pytest.mark.asyncio
@pytest.mark.parametrize("sequences", [[1, 1], [2, 1], [0], [True], [1.0], [None]])
async def test_type_stream_rejects_invalid_positions_before_yield(
    sequences: list[Any],
) -> None:
    store = store_with_rows([{"global_sequence": value} for value in sequences])
    store._deserialize_event = lambda _row: Example()
    iterator = store.stream_by_type(["Example"])
    with pytest.raises(EventStoreError, match="stream page"):
        await anext(iterator)


@pytest.mark.asyncio
async def test_type_stream_validates_start_before_query() -> None:
    store = store_with_rows([])
    with pytest.raises(ValueError, match="from_position"):
        _ = [e async for e in store.stream_by_type(["Example"], True)]
    store.provider.execute_query.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["all", "type"])
async def test_cancelled_upcast_propagates(mode: str) -> None:
    store = store_with_rows([{"global_sequence": 1}])
    store._deserialize_event = lambda _row: Example()
    store._apply_upcasting = AsyncMock(side_effect=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await events(store, mode)
