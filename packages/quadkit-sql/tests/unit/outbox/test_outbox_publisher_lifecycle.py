"""Outbox poller lifecycle is idempotent and does not overlap its own cleanup."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from quadkit.contracts.domain.events import DomainEvent
from quadkit.events.buses import EventBusImpl
from quadkit.sql.orm import SessionmakerExecutor
from quadkit.sql.outbox import OutboxLifecycleError, OutboxPublisher, SQLOutboxStore


@pytest.mark.asyncio
async def test_concurrent_starts_create_only_one_poller() -> None:
    entered = asyncio.Event()
    never = asyncio.Event()
    store = MagicMock()

    async def fetch(*, limit: int) -> list[dict[str, Any]]:
        entered.set()
        await never.wait()
        return []

    store.fetch_pending = AsyncMock(side_effect=fetch)
    relay = OutboxPublisher(store, MagicMock())
    try:
        await asyncio.gather(*(relay.start() for _ in range(50)))
        await asyncio.wait_for(entered.wait(), 2)
        store.fetch_pending.assert_awaited_once()
        assert len(relay._tasks) == 1
    finally:
        await relay.stop()
    await relay.stop()
    assert relay._poll_task is None


@pytest.mark.asyncio
async def test_start_during_stopping_fails_and_concurrent_stops_do_not_recancel() -> (
    None
):
    entered, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    cancellations = 0
    store = MagicMock()

    async def fetch(*, limit: int) -> list[dict[str, Any]]:
        nonlocal cancellations
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancellations += 1
            cleaning.set()
            await release.wait()
            raise
        return []

    store.fetch_pending = AsyncMock(side_effect=fetch)
    relay = OutboxPublisher(store, MagicMock())
    await relay.start()
    await asyncio.wait_for(entered.wait(), 2)
    first = asyncio.create_task(relay.stop())
    await asyncio.wait_for(cleaning.wait(), 2)
    second = asyncio.create_task(relay.stop())
    await asyncio.sleep(0)
    with pytest.raises(OutboxLifecycleError, match="still stopping"):
        await relay.start()
    assert cancellations == 1
    assert not first.done()
    assert not second.done()
    release.set()
    await asyncio.wait_for(asyncio.gather(first, second), 2)
    assert relay._poll_task is None
    await relay.start()
    await relay.stop()


@pytest.mark.asyncio
async def test_cancelled_stop_keeps_restart_blocked_until_cleanup_finishes() -> None:
    entered, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    store = MagicMock()
    cancellations = 0

    async def fetch(*, limit: int) -> list[dict[str, Any]]:
        nonlocal cancellations
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancellations += 1
            cleaning.set()
            await release.wait()
            raise
        return []

    store.fetch_pending = AsyncMock(side_effect=fetch)
    relay = OutboxPublisher(store, MagicMock())
    await relay.start()
    await asyncio.wait_for(entered.wait(), 2)
    stopped = asyncio.create_task(relay.stop())
    await asyncio.wait_for(cleaning.wait(), 2)
    stopped.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stopped
    with pytest.raises(OutboxLifecycleError, match="still stopping"):
        await relay.start()
    assert cancellations == 1
    release.set()
    await asyncio.wait_for(relay.stop(), 2)
    assert cancellations == 1
    await relay.start()
    await relay.stop()


@pytest.mark.asyncio
async def test_cancel_suppressing_fetch_does_not_wait_an_entire_poll_interval() -> None:
    entered = asyncio.Event()
    store = MagicMock()

    async def fetch(*, limit: int) -> list[dict[str, Any]]:
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return []
        return []

    store.fetch_pending = AsyncMock(side_effect=fetch)
    relay = OutboxPublisher(store, MagicMock(), poll_interval=300)
    await relay.start()
    await asyncio.wait_for(entered.wait(), 2)
    await asyncio.wait_for(relay.stop(), 2)
    assert relay._poll_task is None


@pytest.mark.asyncio
async def test_task_creation_failure_closes_coroutine_and_allows_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from quadkit.sql.outbox import publisher as module

    original = module.create_tracked_task
    received: list[Any] = []

    def fail(coro: Any, *args: Any, **kwargs: Any) -> Any:
        received.append(coro)
        raise RuntimeError("creation failed")

    monkeypatch.setattr(module, "create_tracked_task", fail)
    relay = OutboxPublisher(MagicMock(), MagicMock())
    with pytest.raises(RuntimeError, match="creation failed"):
        await relay.start()
    assert received[0].cr_frame is None
    assert relay._poll_task is None
    assert not relay._running
    monkeypatch.setattr(module, "create_tracked_task", original)
    await relay.start()
    await relay.stop()


@pytest.mark.asyncio
async def test_stop_after_previously_caught_cancellation_is_not_spuriously_cancelled() -> (
    None
):
    entered = asyncio.Event()
    store = MagicMock()

    async def fetch(*, limit: int) -> list[dict[str, Any]]:
        entered.set()
        await asyncio.Event().wait()
        return []

    store.fetch_pending = AsyncMock(side_effect=fetch)
    relay = OutboxPublisher(store, MagicMock())
    await relay.start()
    await asyncio.wait_for(entered.wait(), 2)
    current = asyncio.current_task()
    assert current is not None
    current.cancel()
    try:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.sleep(0)
        await relay.stop()
    finally:
        current.uncancel()
    assert relay._poll_task is None


@pytest.mark.asyncio
async def test_failed_poller_is_logged_and_can_be_restarted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from quadkit.concurrency import task_utils

    logger = MagicMock()
    monkeypatch.setattr(task_utils, "logger", logger)
    relay = OutboxPublisher(MagicMock(), MagicMock())

    async def fail() -> None:
        raise RuntimeError("sensitive failure")

    monkeypatch.setattr(relay, "_poll_loop", fail)
    await relay.start()
    previous = relay._poll_task
    assert previous is not None
    await asyncio.wait({previous})
    await asyncio.sleep(0)
    logger.error.assert_called_once_with(
        "background_task_failed", error_type="RuntimeError"
    )
    assert "sensitive" not in str(logger.mock_calls)

    monkeypatch.setattr(relay, "_poll_loop", AsyncMock())
    await relay.start()
    assert relay._poll_task is not previous
    await relay.stop()


@pytest.mark.asyncio
async def test_poller_cannot_stop_itself() -> None:
    store = MagicMock()
    relay = OutboxPublisher(store, MagicMock())
    checked = asyncio.Event()

    async def fetch(*, limit: int) -> list[dict[str, Any]]:
        with pytest.raises(OutboxLifecycleError, match="cannot stop itself"):
            await relay.stop()
        checked.set()
        return []

    store.fetch_pending = AsyncMock(side_effect=fetch)
    await relay.stop()  # no-op before start
    await relay.start()
    try:
        await asyncio.wait_for(checked.wait(), 2)
    finally:
        await relay.stop()


@dataclass(init=False, frozen=True)
class Event(DomainEvent):
    value: int = 0


@pytest.mark.asyncio
async def test_real_sqlite_repeated_start_delivers_one_event(tmp_path: Any) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'lifecycle.db'}")
    bus = EventBusImpl()
    relay = None
    try:
        executor = SessionmakerExecutor(
            async_sessionmaker(engine, expire_on_commit=False)
        )
        store = SQLOutboxStore(executor)
        await store.create_table()
        await store.append_batch([Event(value=7)])
        entered, release, settled = asyncio.Event(), asyncio.Event(), asyncio.Event()
        fetch_count = 0
        original_fetch = store.fetch_pending
        original_mark = store.mark_delivered

        async def fetch(*, limit: int = 100) -> list[dict[str, Any]]:
            nonlocal fetch_count
            fetch_count += 1
            entered.set()
            await release.wait()
            return await original_fetch(limit)

        async def mark(event_id: str) -> None:
            await original_mark(event_id)
            settled.set()

        store.fetch_pending = fetch
        store.mark_delivered = mark
        received: list[int] = []

        async def handler(event: Event) -> None:
            received.append(event.value)

        bus.subscribe(Event, handler)
        relay = OutboxPublisher(
            store, bus, poll_interval=60, event_types={"Event": Event}
        )
        await asyncio.gather(relay.start(), relay.start())
        await asyncio.wait_for(entered.wait(), 2)
        assert fetch_count == 1
        release.set()
        await asyncio.wait_for(settled.wait(), 2)
        await bus.flush()
        assert received == [7]
        assert await original_fetch() == []
    finally:
        if relay is not None:
            await relay.stop()
        await bus.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_stop_after_publish_can_leave_pending_and_replay(tmp_path: Any) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'cancel.db'}")
    bus = EventBusImpl()
    relay = None
    try:
        executor = SessionmakerExecutor(
            async_sessionmaker(engine, expire_on_commit=False)
        )
        store = SQLOutboxStore(executor)
        await store.create_table()
        await store.append_batch([Event(value=9)])
        original_mark = store.mark_delivered
        marking = asyncio.Event()

        async def mark(event_id: str) -> None:
            marking.set()
            await asyncio.Event().wait()

        store.mark_delivered = mark
        received: list[int] = []

        async def handler(event: Event) -> None:
            received.append(event.value)

        bus.subscribe(Event, handler)
        relay = OutboxPublisher(
            store, bus, poll_interval=60, event_types={"Event": Event}
        )
        await relay.start()
        await asyncio.wait_for(marking.wait(), 2)
        await asyncio.wait_for(relay.stop(), 2)
        await bus.flush()
        assert received == [9]
        assert len(await store.fetch_pending()) == 1
        store.mark_delivered = original_mark
        assert await relay.drain() == 1
        await bus.flush()
        assert received == [9, 9]
    finally:
        if relay is not None:
            await relay.stop()
        await bus.close()
        await engine.dispose()
