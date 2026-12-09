"""Bounded and validated outbox drain behavior."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from quadkit.contracts.domain.events import DomainEvent
from quadkit.events.buses import EventBusImpl
from quadkit.result import Ok
from quadkit.sql.orm import SessionmakerExecutor
from quadkit.sql.outbox import (
    OutboxBatchError,
    OutboxDrainLimitError,
    OutboxPublisher,
    SQLOutboxStore,
)


def _row(value: str) -> dict[str, str]:
    return {"id": value, "event_type": "Event", "payload": "{}"}


def _mocks(pages: Any) -> tuple[Any, Any]:
    store = MagicMock()
    store.fetch_pending = AsyncMock(side_effect=pages)
    store.mark_delivered = AsyncMock()
    store.mark_failed = AsyncMock()
    bus = MagicMock()
    bus.publish_raw = AsyncMock(return_value=Ok(None))
    return store, bus


@pytest.mark.parametrize("size", [None, 0, -1, True, 1.0, "1"])
def test_batch_size_requires_positive_integer(size: Any) -> None:
    with pytest.raises(ValueError, match="batch size"):
        OutboxPublisher(MagicMock(), MagicMock(), batch_size=size)


@pytest.mark.parametrize(
    "interval", [None, 0, -1, True, "1", float("nan"), float("inf"), 10**400]
)
def test_poll_interval_requires_finite_positive_number(interval: Any) -> None:
    with pytest.raises(ValueError, match="poll interval"):
        OutboxPublisher(MagicMock(), MagicMock(), poll_interval=interval)


@pytest.mark.asyncio
@pytest.mark.parametrize("maximum", [None, 0, -1, True, 1.0, "1"])
async def test_invalid_drain_limit_fails_before_read(maximum: Any) -> None:
    store, bus = _mocks([])
    with pytest.raises(ValueError, match="drain batch limit"):
        await OutboxPublisher(store, bus).drain(max_batches=maximum)
    store.fetch_pending.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "page",
    [None, (), {}, [_row("a"), _row("b")], [None], [{}], [_row("")], [_row(123)]],
)
async def test_invalid_page_or_row_fails_before_publish(page: Any) -> None:
    store, bus = _mocks([page])
    with pytest.raises(OutboxBatchError):
        await OutboxPublisher(store, bus, batch_size=1).drain()
    bus.publish_raw.assert_not_awaited()
    store.mark_delivered.assert_not_awaited()
    store.mark_failed.assert_not_awaited()


@pytest.mark.asyncio
async def test_duplicate_ids_in_page_fail_before_any_publication() -> None:
    store, bus = _mocks([[_row("sensitive"), _row("sensitive")]])
    with pytest.raises(OutboxBatchError, match="duplicate") as caught:
        await OutboxPublisher(store, bus, batch_size=2).drain()
    assert "sensitive" not in str(caught.value)
    bus.publish_raw.assert_not_awaited()


@pytest.mark.asyncio
async def test_invalid_later_row_prevents_publishing_earlier_row() -> None:
    store, bus = _mocks([[_row("good"), {"payload": "{}"}]])
    with pytest.raises(OutboxBatchError):
        await OutboxPublisher(store, bus, batch_size=2).drain()
    bus.publish_raw.assert_not_awaited()
    store.mark_delivered.assert_not_awaited()


@pytest.mark.asyncio
async def test_repeated_short_page_does_not_republish_or_spin() -> None:
    store, bus = _mocks([[_row("same")], [_row("same")]])
    with pytest.raises(OutboxBatchError, match="Repeated"):
        await asyncio.wait_for(OutboxPublisher(store, bus, batch_size=3).drain(), 2)
    bus.publish_raw.assert_awaited_once()
    store.mark_delivered.assert_awaited_once_with("same")
    assert store.fetch_pending.await_count == 2


@pytest.mark.asyncio
async def test_repeated_full_page_fails_before_duplicate_publication() -> None:
    page = [_row("first"), _row("second")]
    store, bus = _mocks([page, page])
    with pytest.raises(OutboxBatchError, match="Repeated"):
        await asyncio.wait_for(OutboxPublisher(store, bus, batch_size=2).drain(), 2)
    assert bus.publish_raw.await_count == 2
    assert store.mark_delivered.await_count == 2
    assert store.fetch_pending.await_count == 2


@pytest.mark.asyncio
async def test_malformed_later_page_preserves_prior_effects() -> None:
    store, bus = _mocks([[_row("first")], [_row("second"), {}]])
    with pytest.raises(OutboxBatchError):
        await OutboxPublisher(store, bus, batch_size=2).drain()
    bus.publish_raw.assert_awaited_once()
    store.mark_delivered.assert_awaited_once_with("first")


@pytest.mark.asyncio
async def test_short_pages_continue_until_empty() -> None:
    store, bus = _mocks([[_row("a")], [_row("b")], []])
    assert await OutboxPublisher(store, bus, batch_size=4).drain() == 2
    assert bus.publish_raw.await_count == 2
    assert store.fetch_pending.await_count == 3


@pytest.mark.asyncio
async def test_limit_reached_probes_without_publishing_extra() -> None:
    store, bus = _mocks([[_row("a")], [_row("b")], [_row("c")]])
    with pytest.raises(OutboxDrainLimitError, match="batch limit"):
        await OutboxPublisher(store, bus, batch_size=1).drain(max_batches=2)
    assert bus.publish_raw.await_count == 2
    assert store.fetch_pending.await_count == 3
    assert store.fetch_pending.await_args.kwargs["limit"] == 1


@pytest.mark.asyncio
async def test_exact_limit_succeeds_only_when_probe_is_empty() -> None:
    store, bus = _mocks([[_row("a")], [_row("b")], []])
    assert await OutboxPublisher(store, bus, batch_size=1).drain(max_batches=2) == 2
    assert bus.publish_raw.await_count == 2


@pytest.mark.asyncio
async def test_probe_error_propagates_after_prior_publication() -> None:
    store, bus = _mocks([[_row("a")], RuntimeError("backend")])
    with pytest.raises(RuntimeError, match="backend"):
        await OutboxPublisher(store, bus, batch_size=1).drain(max_batches=1)
    bus.publish_raw.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancellation_during_probe_propagates_after_publication() -> None:
    store, bus = _mocks([[_row("a")], asyncio.CancelledError()])
    with pytest.raises(asyncio.CancelledError):
        await OutboxPublisher(store, bus, batch_size=1).drain(max_batches=1)
    bus.publish_raw.assert_awaited_once()
    store.mark_delivered.assert_awaited_once_with("a")


@dataclass(init=False, frozen=True)
class Event(DomainEvent):
    value: int = 0


@pytest.mark.asyncio
async def test_real_sqlite_drain_limit_allows_resume(tmp_path: Any) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'drain.db'}")
    bus = EventBusImpl()
    try:
        executor = SessionmakerExecutor(
            async_sessionmaker(engine, expire_on_commit=False)
        )
        store = SQLOutboxStore(executor)
        await store.create_table()
        await store.append_batch([Event(value=i) for i in range(3)])
        received: list[int] = []

        async def handler(event: Event) -> None:
            received.append(event.value)

        bus.subscribe(Event, handler)
        relay = OutboxPublisher(store, bus, batch_size=2, event_types={"Event": Event})
        with pytest.raises(OutboxDrainLimitError):
            await relay.drain(max_batches=1)
        await bus.flush()
        assert len(received) == 2
        assert len(await store.fetch_pending()) == 1
        assert await relay.drain(max_batches=1) == 1
        await bus.flush()
        assert sorted(received) == [0, 1, 2]
        assert await store.fetch_pending() == []
    finally:
        await bus.close()
        await engine.dispose()
