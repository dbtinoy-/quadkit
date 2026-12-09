"""Outbox publication requires a concrete acknowledgement of acceptance."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from quadkit.contracts.domain.events import DomainEvent
from quadkit.events.buses import EventBusImpl
from quadkit.result import Err, Ok
from quadkit.sql.orm import SessionmakerExecutor
from quadkit.sql.outbox import (
    OutboxPublisher,
    OutboxPublishOutcomeError,
    OutboxSettlementError,
    SQLOutboxStore,
)


@dataclass(init=False, frozen=True)
class Event(DomainEvent):
    value: int = 0


def _row(event_id: str = "id") -> dict[str, str]:
    return {"id": event_id, "event_type": "Event", "payload": "{}"}


def _mocks(result: Any, *, typed: bool) -> tuple[Any, Any, OutboxPublisher]:
    store = MagicMock()
    store.fetch_pending = AsyncMock(return_value=[_row()])
    store.mark_delivered = AsyncMock()
    store.mark_failed = AsyncMock()
    bus = MagicMock()
    bus.publish = AsyncMock(return_value=result)
    bus.publish_raw = AsyncMock(return_value=result)
    relay = OutboxPublisher(store, bus, event_types={"Event": Event} if typed else {})
    return store, bus, relay


class _FalseResult:
    def is_err(self) -> bool:
        return False


class _DerivedOk(Ok[Any, Any]):
    pass


@pytest.mark.asyncio
@pytest.mark.parametrize("typed", [False, True])
@pytest.mark.parametrize(
    "result",
    [
        None,
        False,
        True,
        0,
        "ok",
        {},
        _FalseResult(),
        Ok(False),
        Ok(0),
        _DerivedOk(None),
    ],
)
async def test_malformed_ack_does_not_settle(typed: bool, result: Any) -> None:
    store, bus, relay = _mocks(result, typed=typed)
    with pytest.raises(OutboxPublishOutcomeError, match="unknown outcome"):
        await relay._process_batch()
    store.mark_delivered.assert_not_awaited()
    store.mark_failed.assert_not_awaited()
    (bus.publish if typed else bus.publish_raw).assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("typed", [False, True])
async def test_explicit_rejection_remains_failed_and_is_redacted(typed: bool) -> None:
    store, _, relay = _mocks(Err(RuntimeError("sensitive upstream data")), typed=typed)
    assert await relay._process_batch() == 1
    store.mark_failed.assert_awaited_once_with("id", "publish_failed")
    store.mark_delivered.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("typed", [False, True])
async def test_concrete_ok_none_is_accepted(typed: bool) -> None:
    store, _, relay = _mocks(Ok(None), typed=typed)
    assert await relay._process_batch() == 1
    store.mark_delivered.assert_awaited_once_with("id")
    store.mark_failed.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("typed", [False, True])
async def test_raised_bus_error_is_unknown_without_backend_details(
    typed: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from quadkit.sql.outbox import publisher as module

    store, bus, relay = _mocks(None, typed=typed)
    method = bus.publish if typed else bus.publish_raw
    method.side_effect = RuntimeError("sensitive failure")
    logger = MagicMock()
    monkeypatch.setattr(module, "logger", logger)
    with pytest.raises(OutboxPublishOutcomeError, match="unknown outcome") as caught:
        await relay._process_batch()
    assert "sensitive failure" not in str(caught.value)
    assert "sensitive failure" not in str(logger.mock_calls)
    store.mark_failed.assert_not_awaited()
    store.mark_delivered.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("typed", [False, True])
async def test_bus_method_lookup_error_is_uncertain(typed: bool) -> None:
    class Bus:
        @property
        def publish(self) -> Any:
            raise RuntimeError("secret lookup failure")

        @property
        def publish_raw(self) -> Any:
            raise RuntimeError("secret lookup failure")

    store, _, relay = _mocks(None, typed=typed)
    relay._event_bus = Bus()
    with pytest.raises(OutboxPublishOutcomeError, match="unknown outcome"):
        await relay._process_batch()
    store.mark_delivered.assert_not_awaited()
    store.mark_failed.assert_not_awaited()


@pytest.mark.asyncio
async def test_raw_descriptor_attribute_error_is_uncertain() -> None:
    class Bus:
        @property
        def publish_raw(self) -> Any:
            raise AttributeError("secret lookup failure")

    store, _, relay = _mocks(None, typed=False)
    relay._event_bus = Bus()
    with pytest.raises(OutboxPublishOutcomeError):
        await relay._process_batch()
    store.mark_failed.assert_not_awaited()
    store.mark_delivered.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_raw_publisher_is_unregistered() -> None:
    store, _, relay = _mocks(None, typed=False)
    relay._event_bus = object()
    assert await relay._process_batch() == 1
    store.mark_failed.assert_awaited_once_with("id", "unregistered_event_type")
    store.mark_delivered.assert_not_awaited()


@pytest.mark.asyncio
async def test_uncertain_publication_does_not_block_other_rows_in_batch() -> None:
    store, bus, relay = _mocks(None, typed=False)
    store.fetch_pending.return_value = [_row("unknown"), _row("accepted")]
    bus.publish_raw.side_effect = [None, Ok(None)]
    with pytest.raises(OutboxPublishOutcomeError):
        await relay._process_batch()
    assert bus.publish_raw.await_count == 2
    store.mark_delivered.assert_awaited_once_with("accepted")
    store.mark_failed.assert_not_awaited()


@pytest.mark.asyncio
async def test_settlement_error_takes_precedence_when_both_outcomes_are_unknown() -> (
    None
):
    store, bus, relay = _mocks(None, typed=False)
    store.fetch_pending.return_value = [_row("unknown"), _row("accepted")]
    bus.publish_raw.side_effect = [None, Ok(None)]
    store.mark_delivered.side_effect = RuntimeError("database uncertain")
    with pytest.raises(OutboxSettlementError):
        await relay._process_batch()
    store.mark_failed.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancelled_bus_call_propagates_without_settlement() -> None:
    store, bus, relay = _mocks(None, typed=False)
    bus.publish_raw.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await relay._process_batch()
    store.mark_delivered.assert_not_awaited()
    store.mark_failed.assert_not_awaited()


@pytest.mark.asyncio
async def test_real_event_bus_exception_after_enqueue_leaves_pending_and_can_duplicate(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'publish.db'}")
    bus = EventBusImpl()
    try:
        executor = SessionmakerExecutor(
            async_sessionmaker(engine, expire_on_commit=False)
        )
        store = SQLOutboxStore(executor)
        await store.create_table()
        await store.append_batch([Event(value=42)])
        received: list[Event] = []

        async def handler(event: Event) -> None:
            received.append(event)

        bus.subscribe(Event, handler)
        hook = bus._emit_published_hook
        monkeypatch.setattr(
            bus,
            "_emit_published_hook",
            AsyncMock(side_effect=RuntimeError("secret hook")),
        )
        relay = OutboxPublisher(store, bus, event_types={"Event": Event})
        with pytest.raises(OutboxPublishOutcomeError, match="unknown outcome"):
            await relay.drain()
        await bus.flush()
        assert [event.value for event in received] == [42]
        pending = await store.fetch_pending()
        assert len(pending) == 1
        row = (
            await executor.fetch_all(
                "SELECT status, error FROM outbox_events", trusted=True
            )
        )[0]
        assert row == {"status": "pending", "error": None}

        monkeypatch.setattr(bus, "_emit_published_hook", hook)
        assert await relay.drain() == 1
        await bus.flush()
        assert [event.value for event in received] == [42, 42]
        assert received[0].event_id == received[1].event_id
    finally:
        await bus.close()
        await engine.dispose()
