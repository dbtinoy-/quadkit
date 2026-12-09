"""Per-instance poller lifecycle and its SQLite handoff boundary."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from test_outbox_sqlite_staging import OrderSubmitted, setup_stores

from quadkit.events.stores import (
    InMemoryEventStore,
    OutboxLifecycleError,
    OutboxPublisher,
)


class Relay(OutboxPublisher):
    def __init__(self, callback: Any) -> None:
        super().__init__(InMemoryEventStore(), poll_interval=300)
        self.callback = callback

    async def publish_pending(self) -> int:
        return await self.callback()


@pytest.mark.asyncio
async def test_concurrent_starts_and_stops_use_one_poller() -> None:
    entered = asyncio.Event()
    callback = AsyncMock()

    async def wait() -> int:
        entered.set()
        await asyncio.Event().wait()
        return 0

    callback.side_effect = wait
    relay = Relay(callback)
    await asyncio.gather(*(relay.start() for _ in range(50)))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        callback.assert_awaited_once()
        assert len(relay._tasks) == 1
    finally:
        await asyncio.gather(*(relay.stop() for _ in range(10)))
    assert relay._task is None
    await relay.stop()


@pytest.mark.asyncio
async def test_cancelled_stop_and_concurrent_stops_do_not_recancel_cleanup() -> None:
    entered, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    cancellations = 0

    async def wait() -> int:
        nonlocal cancellations
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancellations += 1
            cleaning.set()
            await release.wait()
            raise
        return 0

    relay = Relay(wait)
    await relay.start()
    await asyncio.wait_for(entered.wait(), 2)
    first = asyncio.create_task(relay.stop())
    try:
        await asyncio.wait_for(cleaning.wait(), 2)
        second = asyncio.create_task(relay.stop())
        await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        with pytest.raises(OutboxLifecycleError, match="still stopping"):
            await relay.start()
        assert cancellations == 1
        assert not second.done()
        release.set()
        await asyncio.wait_for(second, 2)
        assert cancellations == 1
        await relay.start()
    finally:
        release.set()
        await relay.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("raise_after_cancel", [False, True])
async def test_suppressed_cancellation_does_not_sleep_before_exit(
    raise_after_cancel: bool,
) -> None:
    entered = asyncio.Event()

    async def wait() -> int:
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            if raise_after_cancel:
                raise RuntimeError("private") from None
            return 0
        return 0

    relay = Relay(wait)
    await relay.start()
    await asyncio.wait_for(entered.wait(), 2)
    await asyncio.wait_for(relay.stop(), 2)
    assert relay._task is None


@pytest.mark.asyncio
async def test_creation_failure_closes_coroutine_and_allows_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from quadkit.events.stores import outbox

    original = outbox.create_tracked_task
    coroutines = []

    def fail(coro: Any, *args: Any, **kwargs: Any) -> Any:
        coroutines.append(coro)
        raise RuntimeError("creation failed")

    relay = Relay(AsyncMock(return_value=0))
    monkeypatch.setattr(outbox, "create_tracked_task", fail)
    with pytest.raises(RuntimeError, match="creation failed"):
        await relay.start()
    assert coroutines[0].cr_frame is None
    assert relay._task is None
    assert relay._running is False
    monkeypatch.setattr(outbox, "create_tracked_task", original)
    await relay.start()
    await relay.stop()


@pytest.mark.asyncio
async def test_failed_poller_logged_and_can_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from quadkit.concurrency import task_utils

    logger = MagicMock()
    monkeypatch.setattr(task_utils, "logger", logger)
    relay = Relay(AsyncMock(return_value=0))

    async def fail() -> None:
        raise RuntimeError("private details")

    monkeypatch.setattr(relay, "_run", fail)
    await relay.start()
    old = relay._task
    assert old is not None
    await asyncio.wait({old})
    await asyncio.sleep(0)
    logger.error.assert_called_once_with(
        "background_task_failed", error_type="RuntimeError"
    )
    assert "private" not in str(logger.mock_calls)
    monkeypatch.setattr(relay, "_run", AsyncMock())
    await relay.start()
    assert relay._task is not old
    await relay.stop()


@pytest.mark.asyncio
async def test_stop_after_already_caught_cancellation() -> None:
    entered = asyncio.Event()

    async def callback() -> int:
        entered.set()
        await asyncio.Event().wait()
        return 0

    relay = Relay(callback)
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
    assert relay._task is None


@pytest.mark.asyncio
async def test_poller_cannot_stop_itself() -> None:
    checked = asyncio.Event()
    relay = Relay(None)

    async def callback() -> int:
        with pytest.raises(OutboxLifecycleError, match="cannot stop itself"):
            await relay.stop()
        checked.set()
        return 0

    relay.callback = callback
    await relay.start()
    try:
        await asyncio.wait_for(checked.wait(), 2)
    finally:
        await relay.stop()


@pytest.mark.asyncio
async def test_stop_after_handoff_may_leave_row_pending_and_replay() -> None:
    db, store = await setup_stores(False)
    store.register_event_type("OrderSubmitted", OrderSubmitted)
    event = OrderSubmitted(order="example", details={})
    handed_off, marking = asyncio.Event(), asyncio.Event()
    received = []

    class Sink:
        async def deliver(self, event: Any) -> None:
            received.append(event)
            handed_off.set()

    original_update = db.execute_update

    async def blocked_update(*args: Any, **kwargs: Any) -> Any:
        marking.set()
        await asyncio.Event().wait()

    relay = OutboxPublisher(store, acknowledged_sink=Sink())
    try:
        await store.append("orders", [event])
        db.execute_update = blocked_update
        await asyncio.gather(relay.start(), relay.start())
        await asyncio.wait_for(handed_off.wait(), 2)
        await asyncio.wait_for(marking.wait(), 2)
        await asyncio.wait_for(relay.stop(), 2)
        assert received == [event]
        result = await db.execute_query("SELECT status FROM event_outbox")
        assert result.rows[0]["status"] == "pending"
        db.execute_update = original_update
        assert await relay.publish_pending() == 1
        assert received == [event, event]
    finally:
        await relay.stop()
        await db.disconnect()
