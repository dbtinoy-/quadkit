"""Scheduled-worker lifecycle, admission and cancellation contracts."""

import asyncio
import inspect
import math
from unittest.mock import MagicMock

import pytest

from quadkit.tasks.background_task_manager import BackgroundTaskManager
from quadkit.tasks.scheduled_worker import OnErrorPolicy, ScheduledWorker


class Worker(ScheduledWorker):
    """Configurable test worker."""

    def __init__(self, manager, *, func=None, **kwargs):
        super().__init__(manager, **kwargs)
        self.func = func

    async def run_cycle(self):
        """Run the configured test cycle."""
        if self.func:
            await self.func()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("interval_seconds", 0),
        ("interval_seconds", True),
        ("interval_seconds", math.inf),
        ("interval_seconds", 10**1000),
        ("initial_delay_seconds", -1),
        ("initial_delay_seconds", math.nan),
        ("max_jitter_seconds", "1"),
        ("max_jitter_seconds", 365 * 24 * 3600 + 1),
    ],
)
async def test_invalid_settings_fail_before_scheduling(field, value):
    """Invalid settings fail before scheduling."""
    manager = BackgroundTaskManager()
    worker = Worker(manager)
    setattr(worker, field, value)
    with pytest.raises(ValueError, match=field):
        await worker.start()
    assert worker._task is None
    assert manager.pending_count == 0
    await manager.shutdown()


@pytest.mark.asyncio
async def test_policy_must_be_enum():
    """Policy must be enum."""
    manager = BackgroundTaskManager()
    worker = Worker(manager)
    worker.on_error_policy = "STOP"
    with pytest.raises(TypeError, match="on_error_policy"):
        await worker.start()
    assert manager.pending_count == 0
    await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [-1, True, math.nan, math.inf, "1", 10**1000])
async def test_invalid_grace_does_not_signal_stop(value):
    """Invalid grace does not signal stop."""
    manager = BackgroundTaskManager()
    started = asyncio.Event()

    async def cycle():
        started.set()
        await asyncio.Event().wait()

    worker = Worker(manager, func=cycle)
    await worker.start()
    try:
        await started.wait()
        with pytest.raises(ValueError, match="grace_seconds"):
            await worker.stop(value)
        assert not worker._stop_event.is_set()
        assert not worker._task.done()
    finally:
        await worker.stop(0)
        await manager.shutdown()


@pytest.mark.asyncio
async def test_cancelled_stop_during_grace_does_not_cancel_cycle_and_can_join():
    """Cancelled stop during grace does not cancel cycle and can join."""
    manager = BackgroundTaskManager()
    started, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def cycle():
        started.set()
        await release.wait()
        finished.set()

    worker = Worker(manager, func=cycle)
    await worker.start()
    await started.wait()
    stop = asyncio.create_task(worker.stop(10))
    await asyncio.sleep(0)
    stop.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stop
    assert worker._stop_event.is_set()
    assert not worker._task.cancelling()
    with pytest.raises(RuntimeError, match="stopping"):
        await worker.start()
    release.set()
    await worker.stop(1)
    assert finished.is_set()
    assert worker._task.done()
    await manager.shutdown()


@pytest.mark.asyncio
async def test_concurrent_stops_and_cancelled_waiter_do_not_recancel_cleanup():
    """Concurrent stops and cancelled waiter do not recancel cleanup."""
    manager = BackgroundTaskManager()
    started, cleaning, release, finished = (asyncio.Event() for _ in range(4))

    async def cycle():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()
            finished.set()

    worker = Worker(manager, func=cycle)
    await worker.start()
    await started.wait()
    first = asyncio.create_task(worker.stop(0))
    await cleaning.wait()
    second = asyncio.create_task(worker.stop(0))
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert not worker._task.done()
    assert not second.done()
    release.set()
    await asyncio.wait_for(second, 1)
    assert finished.is_set()
    assert worker._task.cancelled()
    await manager.shutdown()


@pytest.mark.asyncio
async def test_self_stop_rejected_and_restart_after_completion():
    """Self stop rejected and restart after completion."""
    manager = BackgroundTaskManager()
    started, release = asyncio.Event(), asyncio.Event()
    attempts = []
    worker = Worker(manager)

    async def cycle():
        with pytest.raises(RuntimeError, match="cannot stop itself"):
            await worker.stop(0)
        attempts.append(1)
        started.set()
        await release.wait()

    worker.func = cycle
    await worker.start()
    await started.wait()
    assert not worker._stop_event.is_set()
    release.set()
    await worker.stop(1)
    first = worker._task
    started.clear()
    await worker.start()
    await started.wait()
    await worker.stop(1)
    assert worker._task is not first
    assert len(attempts) == 2
    await manager.shutdown()


@pytest.mark.asyncio
async def test_running_settings_are_snapshot_until_next_start():
    """Running settings are snapshot until next start."""
    manager = BackgroundTaskManager()
    entered, release = asyncio.Event(), asyncio.Event()
    sleeps = []
    worker = Worker(manager, interval_seconds=3, max_jitter_seconds=0)

    async def cycle():
        entered.set()
        await release.wait()

    async def sleep(seconds):
        sleeps.append(seconds)
        worker._stop_event.set()

    worker.func = cycle
    worker._interruptible_sleep = sleep
    await worker.start()
    await entered.wait()
    worker.interval_seconds = 17
    worker.max_jitter_seconds = 8
    worker.on_error_policy = OnErrorPolicy.STOP
    release.set()
    await worker._task
    assert sleeps == [3]
    await worker.stop()
    await manager.shutdown()


@pytest.mark.asyncio
async def test_tracking_failure_closes_unscheduled_coroutine():
    """Tracking failure closes unscheduled coroutine."""
    captured = []

    class FailingManager:
        def track_named(self, name, coro):
            captured.append(coro)
            raise RuntimeError("rejected")

    worker = Worker(FailingManager())
    with pytest.raises(RuntimeError, match="rejected"):
        await worker.start()
    assert inspect.getcoroutinestate(captured[0]) == inspect.CORO_CLOSED
    assert worker._task is None


@pytest.mark.asyncio
async def test_logger_failures_do_not_change_lifecycle_or_error_policy(monkeypatch):
    """Logger failures do not change lifecycle or error policy."""
    import quadkit.tasks.scheduled_worker as module

    manager = BackgroundTaskManager()
    entered = asyncio.Event()

    async def cycle():
        entered.set()
        raise ValueError("private")

    logger = MagicMock()
    logger.info.side_effect = RuntimeError("private")
    logger.warning.side_effect = RuntimeError("private")
    logger.error.side_effect = RuntimeError("private")
    monkeypatch.setattr(module, "logger", logger)
    worker = Worker(manager, func=cycle, on_error_policy=OnErrorPolicy.STOP)
    await worker.start()
    await entered.wait()
    await worker._task
    await worker.stop()
    assert worker._task.done()
    await manager.shutdown()


@pytest.mark.asyncio
async def test_foreign_loop_stop_fails_before_signalling():
    """Lifecycle calls cannot move a live worker to a foreign event loop."""
    manager = BackgroundTaskManager()
    started = asyncio.Event()

    async def cycle():
        started.set()
        await asyncio.Event().wait()

    worker = Worker(manager, func=cycle)
    await worker.start()
    await started.wait()

    def foreign():
        with pytest.raises(RuntimeError, match="different event loop"):
            asyncio.run(worker.stop(0))

    await asyncio.to_thread(foreign)
    assert not worker._stop_event.is_set()
    assert not worker._task.done()
    await worker.stop(0)
    await manager.shutdown()
