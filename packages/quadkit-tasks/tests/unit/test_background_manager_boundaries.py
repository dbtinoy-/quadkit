"""Background manager admission, ownership and shutdown races."""

from __future__ import annotations

import asyncio
import inspect
import math

import pytest

from quadkit.tasks.background_task_manager import BackgroundTaskManager


@pytest.mark.asyncio
async def test_tracks_future_and_custom_awaitable():
    """Tracks future and custom awaitable."""
    manager = BackgroundTaskManager()
    future = asyncio.get_running_loop().create_future()
    task = manager.track_named("future", future)
    future.set_result("value")
    assert await task == "value"
    assert task.get_name() == "future"

    class Custom:
        def __await__(self):
            return asyncio.sleep(0, result=42).__await__()

    assert await manager.track(Custom()) == 42
    await manager.shutdown()


@pytest.mark.asyncio
async def test_shutdown_rejects_new_work_and_closes_fresh_coroutines():
    """Shutdown rejects new work and closes fresh coroutines."""
    manager = BackgroundTaskManager()
    await manager.shutdown()
    future = asyncio.get_running_loop().create_future()
    with pytest.raises(RuntimeError, match="shut down"):
        manager.track(future)
    assert not future.done()
    coro = asyncio.sleep(0)
    with pytest.raises(RuntimeError, match="shut down"):
        manager.track_named("name", coro)
    assert inspect.getcoroutinestate(coro) == inspect.CORO_CLOSED


@pytest.mark.asyncio
async def test_new_tasks_rejected_while_existing_task_is_finalizing():
    """New tasks rejected while existing task is finalizing."""
    manager = BackgroundTaskManager()
    entered, release = asyncio.Event(), asyncio.Event()

    async def work():
        try:
            await asyncio.Event().wait()
        finally:
            entered.set()
            await release.wait()

    task = manager.track(work())
    await asyncio.sleep(0)
    shutdown = asyncio.create_task(manager.shutdown(1))
    await asyncio.wait_for(entered.wait(), 1)
    coro = asyncio.sleep(0)
    with pytest.raises(RuntimeError, match="shut down"):
        manager.track(coro)
    assert inspect.getcoroutinestate(coro) == inspect.CORO_CLOSED
    release.set()
    await shutdown
    assert task.cancelled()
    assert manager.pending_count == 0


@pytest.mark.asyncio
async def test_concurrent_shutdown_timeout_does_not_cancel_twice():
    """Concurrent shutdown timeout does not cancel twice."""
    manager = BackgroundTaskManager()
    entered, release = asyncio.Event(), asyncio.Event()

    async def work():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            entered.set()
            await release.wait()

    task = manager.track(work())
    await asyncio.sleep(0)
    first = asyncio.create_task(manager.shutdown(1))
    await entered.wait()
    await asyncio.wait_for(manager.shutdown(0.01), 0.5)
    assert not task.done()
    release.set()
    await first
    await task
    assert manager.pending_count == 0


@pytest.mark.asyncio
async def test_cancelled_shutdown_leaves_admission_closed_and_can_retry():
    """Cancelled shutdown leaves admission closed and can retry."""
    manager = BackgroundTaskManager()
    entered, release = asyncio.Event(), asyncio.Event()

    async def work():
        try:
            await asyncio.Event().wait()
        finally:
            entered.set()
            await release.wait()

    task = manager.track(work())
    await asyncio.sleep(0)
    shutdown = asyncio.create_task(manager.shutdown(1))
    await entered.wait()
    shutdown.cancel()
    with pytest.raises(asyncio.CancelledError):
        await shutdown
    coro = asyncio.sleep(0)
    with pytest.raises(RuntimeError, match="shut down"):
        manager.track(coro)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    await manager.shutdown()


@pytest.mark.asyncio
async def test_managed_task_cannot_shutdown_its_manager():
    """Managed task cannot shutdown its manager."""
    manager = BackgroundTaskManager()

    async def attempt():
        with pytest.raises(RuntimeError, match="own manager"):
            await manager.shutdown()
        return "done"

    assert await manager.track(attempt()) == "done"
    assert await manager.track(asyncio.sleep(0, result="open")) == "open"
    await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [-1, True, math.nan, math.inf, "1", 10**1000])
async def test_invalid_timeout_does_not_close_admission(value):
    """Invalid timeout does not close admission."""
    manager = BackgroundTaskManager()
    with pytest.raises(ValueError, match="timeout"):
        await manager.shutdown(value)
    assert await manager.track(asyncio.sleep(0, result=1)) == 1
    await manager.shutdown()


@pytest.mark.asyncio
async def test_cancel_waiting_shutdown_does_not_leak_lock():
    """Canceling a lock waiter does not strand later shutdown calls."""
    manager = BackgroundTaskManager()
    entered, release = asyncio.Event(), asyncio.Event()

    async def work():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            entered.set()
            await release.wait()

    task = manager.track(work())
    await asyncio.sleep(0)
    first = asyncio.create_task(manager.shutdown(1))
    await entered.wait()
    waiter = asyncio.create_task(manager.shutdown(1))
    await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    release.set()
    await first
    await task
    await asyncio.wait_for(manager.shutdown(1), 1)
