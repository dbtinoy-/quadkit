"""Publisher settlement errors do not permanently fail accepted events."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from quadkit.contracts.domain.events import DomainEvent
from quadkit.events.buses import EventBusImpl
from quadkit.result import Err, Ok
from quadkit.sql.orm import SessionmakerExecutor
from quadkit.sql.outbox import OutboxPublisher, OutboxSettlementError, SQLOutboxStore


@dataclass(init=False, frozen=True)
class Changed(DomainEvent):
    value: int = 0


class _FaultingStore:
    def __init__(self, store: SQLOutboxStore, *, after_commit: bool) -> None:
        self.store = store
        self.after_commit = after_commit
        self.failed_once = False
        self.mark_failed = AsyncMock(wraps=store.mark_failed)

    async def fetch_pending(self, limit: int = 100) -> list[dict[str, Any]]:
        return await self.store.fetch_pending(limit)

    async def mark_delivered(self, event_id: str) -> None:
        if not self.failed_once:
            self.failed_once = True
            if self.after_commit:
                await self.store.mark_delivered(event_id)
            raise RuntimeError("private status-write details")
        await self.store.mark_delivered(event_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("after_commit", [False, True])
async def test_real_sqlite_status_failure_leaves_unknown_outcome(
    tmp_path: Path, after_commit: bool
) -> None:
    """An accepted event is not marked failed on either side of a lost ack."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'outbox.db'}")
    bus = EventBusImpl()
    try:
        executor = SessionmakerExecutor(
            async_sessionmaker(engine, expire_on_commit=False)
        )
        store = SQLOutboxStore(executor)
        await store.create_table()
        await store.append_batch([Changed(value=7)])
        seen: list[Changed] = []

        async def handler(event: Changed) -> None:
            seen.append(event)

        bus.subscribe(Changed, handler)
        fault = _FaultingStore(store, after_commit=after_commit)
        relay = OutboxPublisher(
            fault, bus, batch_size=1, event_types={"Changed": Changed}
        )
        with pytest.raises(OutboxSettlementError, match="unknown outcome") as caught:
            await asyncio.wait_for(relay.drain(), 2)
        assert "private status-write details" not in str(caught.value)
        fault.mark_failed.assert_not_awaited()
        await bus.flush()
        assert len(seen) == 1
        row = (
            await executor.fetch_all(
                "SELECT status, error FROM outbox_events", trusted=True
            )
        )[0]
        assert row["status"] == ("delivered" if after_commit else "pending")
        assert row["error"] is None

        assert await relay.drain() == (0 if after_commit else 1)
        await bus.flush()
        assert len(seen) == (1 if after_commit else 2)
    finally:
        await bus.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_persisted_failure_reason_is_constant_not_upstream_content(
    tmp_path: Path,
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'failure.db'}")
    try:
        executor = SessionmakerExecutor(
            async_sessionmaker(engine, expire_on_commit=False)
        )
        store = SQLOutboxStore(executor)
        await store.create_table()
        await store.append_batch([Changed(value=123)])
        bus = MagicMock()
        bus.publish_raw = AsyncMock(return_value=Err(RuntimeError("password=private")))
        await OutboxPublisher(store, bus).drain()
        row = (
            await executor.fetch_all(
                "SELECT status, error FROM outbox_events", trusted=True
            )
        )[0]
        assert row == {"status": "failed", "error": "publish_failed"}
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("after_commit", [False, True])
async def test_real_sqlite_failed_status_write_has_unknown_outcome(
    tmp_path: Path, after_commit: bool
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'failed-status.db'}")
    try:
        executor = SessionmakerExecutor(
            async_sessionmaker(engine, expire_on_commit=False)
        )
        store = SQLOutboxStore(executor)
        await store.create_table()
        await store.append_batch([Changed(value=7)])
        original = store.mark_failed

        async def fail_status(event_id: str, reason: str) -> None:
            if after_commit:
                await original(event_id, reason)
            raise RuntimeError("private database details")

        store.mark_failed = fail_status
        bus = MagicMock()
        bus.publish_raw = AsyncMock(
            return_value=Err(RuntimeError("private upstream details"))
        )
        with pytest.raises(OutboxSettlementError, match="unknown outcome"):
            await asyncio.wait_for(OutboxPublisher(store, bus, batch_size=1).drain(), 2)
        row = (
            await executor.fetch_all(
                "SELECT status, error FROM outbox_events", trusted=True
            )
        )[0]
        assert row["status"] == ("failed" if after_commit else "pending")
        assert row["error"] == ("publish_failed" if after_commit else None)
        bus.publish_raw.assert_awaited_once()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_failed_settlement_continues_batch_then_stops_drain() -> None:
    store = MagicMock()
    rows = [
        {"id": "1", "event_type": "first", "payload": "{}"},
        {"id": "2", "event_type": "second", "payload": "{}"},
    ]
    store.fetch_pending = AsyncMock(return_value=rows)
    store.mark_delivered = AsyncMock(side_effect=[RuntimeError("sensitive"), None])
    store.mark_failed = AsyncMock()
    bus = MagicMock()
    bus.publish_raw = AsyncMock(return_value=Ok(None))
    with pytest.raises(OutboxSettlementError, match="unknown outcome"):
        await asyncio.wait_for(OutboxPublisher(store, bus, batch_size=2).drain(), 2)
    assert bus.publish_raw.await_count == 2
    assert store.mark_delivered.await_count == 2
    store.mark_failed.assert_not_awaited()
    store.fetch_pending.assert_awaited_once()


@pytest.mark.asyncio
async def test_poll_failure_logs_no_traceback_or_backend_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from quadkit.sql.outbox import publisher as module

    store = MagicMock()
    store.fetch_pending = AsyncMock(
        side_effect=RuntimeError("sensitive backend detail")
    )
    logger = MagicMock()
    monkeypatch.setattr(module, "logger", logger)
    relay = OutboxPublisher(store, MagicMock(), poll_interval=60)
    relay._running = True
    task = asyncio.create_task(relay._poll_loop())
    try:
        for _ in range(10):
            if logger.error.called:
                break
            await asyncio.sleep(0)
        logger.error.assert_called_once_with(
            "outbox_poll_error", error_type="RuntimeError"
        )
        assert "sensitive" not in str(logger.mock_calls)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_cancellation_during_status_write_propagates_without_marking_failed() -> (
    None
):
    store = MagicMock()
    store.fetch_pending = AsyncMock(
        return_value=[{"id": "1", "event_type": "A", "payload": "{}"}]
    )
    store.mark_delivered = AsyncMock(side_effect=asyncio.CancelledError())
    store.mark_failed = AsyncMock()
    bus = MagicMock()
    bus.publish_raw = AsyncMock(return_value=Ok(None))
    with pytest.raises(asyncio.CancelledError):
        await OutboxPublisher(store, bus).drain()
    store.mark_failed.assert_not_awaited()
