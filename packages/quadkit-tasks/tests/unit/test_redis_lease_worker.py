"""Lease worker lifecycle, renewal, uncertainty and failure boundaries."""

# ruff: noqa: D103

import asyncio
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from quadkit.tasks.backends.redis_lease import RedisLeaseDelivery, RedisLeaseQueue
from quadkit.tasks.execution.redis_lease_worker import (
    RedisLeaseHandlerError,
    RedisLeaseLostError,
    RedisLeaseWorker,
    RedisLeaseWorkerError,
)

pytestmark = pytest.mark.asyncio


def setup(handler, *, lease_ms=1000, interval=30, timeout=30):
    client = type("Client", (), {"eval": AsyncMock()})()
    queue = RedisLeaseQueue(client, "unit", uuid4())
    delivery = RedisLeaseDelivery("job", uuid4(), {"x": [1]}, 123)
    queue.claim = AsyncMock(return_value=delivery)
    queue.renew = AsyncMock(return_value=456)
    queue.ack = AsyncMock(return_value=True)
    queue.release = AsyncMock(return_value=True)
    worker = RedisLeaseWorker(
        queue,
        handler,
        lease_ms=lease_ms,
        renew_interval_ms=interval,
        renew_timeout_ms=timeout,
    )
    return queue, delivery, worker


async def handler(delivery):
    return None


@pytest.mark.parametrize(
    "kwargs",
    [
        {"lease_ms": True},
        {"lease_ms": 0},
        {"lease_ms": 86_400_001},
        {"renew_interval_ms": 0},
        {"renew_timeout_ms": False},
        {"lease_ms": 100, "renew_interval_ms": 50, "renew_timeout_ms": 50},
    ],
)
async def test_configuration_validates_before_use(kwargs):
    q, _, _ = setup(handler)
    with pytest.raises(ValueError, match=r"lease|renew"):
        RedisLeaseWorker(q, handler, **kwargs)
    with pytest.raises(TypeError, match="queue"):
        RedisLeaseWorker(object(), handler)
    with pytest.raises(TypeError, match="handler"):
        RedisLeaseWorker(q, None)


async def test_no_work_success_and_sequential_reuse():
    q, delivery, worker = setup(handler)
    q.claim.return_value = None
    assert await worker.run_once() is False
    q.renew.assert_not_awaited()
    q.ack.assert_not_awaited()
    q.claim.return_value = delivery
    assert await worker.run_once() is True
    q.renew.assert_awaited_once_with("job", delivery.receipt, lease_ms=1000)
    q.ack.assert_awaited_once_with("job", delivery.receipt)
    q.release.assert_not_awaited()


@pytest.mark.parametrize("failure", [None, False, True, "123"])
async def test_initial_unconfirmed_renew_refuses_handler(failure):
    calls = []

    async def handle(delivery):
        calls.append(delivery)

    q, _, worker = setup(handle)
    q.renew.return_value = failure
    with pytest.raises(RedisLeaseLostError):
        await worker.run_once()
    assert calls == []
    q.ack.assert_not_awaited()
    q.release.assert_not_awaited()


async def test_initial_renew_timeout_or_exception_never_runs_handler():
    calls = []

    async def handle(delivery):
        calls.append(1)

    q, _, worker = setup(handle, interval=5, timeout=5)

    async def slow(*args, **kwargs):
        await asyncio.Event().wait()

    q.renew.side_effect = slow
    with pytest.raises(RedisLeaseLostError, match="unknown"):
        await worker.run_once()
    q.renew.side_effect = OSError("private secret")
    with pytest.raises(RedisLeaseLostError, match="unknown") as error:
        await worker.run_once()
    assert "private" not in str(error.value)
    assert calls == []


@pytest.mark.parametrize("mode", ["exception", "sync", "return"])
async def test_handler_failures_are_redacted_and_left_in_flight(mode):
    async def broken(delivery):
        if mode == "exception":
            raise ValueError("private secret")
        return {"bad": "return"}

    def sync(delivery):
        return None

    q, _, worker = setup(sync if mode == "sync" else broken)
    with pytest.raises(RedisLeaseHandlerError) as error:
        await worker.run_once()
    assert "private" not in str(error.value)
    q.ack.assert_not_awaited()
    q.release.assert_not_awaited()


async def test_renewal_loss_cancels_and_joins_handler():
    entered = asyncio.Event()
    cleanup = asyncio.Event()
    release = asyncio.Event()

    async def handle(delivery):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleanup.set()
            await release.wait()

    q, _, worker = setup(handle, interval=5, timeout=20)
    q.renew.side_effect = [456, None]
    task = asyncio.create_task(worker.run_once())
    await asyncio.wait_for(entered.wait(), 1)
    await asyncio.wait_for(cleanup.wait(), 1)
    assert not task.done()
    with pytest.raises(RedisLeaseWorkerError, match="already active"):
        await worker.run_once()
    release.set()
    with pytest.raises(RedisLeaseLostError):
        await task
    q.ack.assert_not_awaited()
    q.release.assert_not_awaited()


async def test_cancellation_waits_for_cleanup_even_if_repeated():
    entered, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = []

    async def handle(delivery):
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            calls.append("cancel")
            cleaning.set()
            await release.wait()
            raise

    q, _, worker = setup(handle)
    task = asyncio.create_task(worker.run_once())
    await asyncio.wait_for(entered.wait(), 1)
    task.cancel()
    await asyncio.wait_for(cleaning.wait(), 1)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    with pytest.raises(RedisLeaseWorkerError, match="already active"):
        await worker.run_once()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert calls == ["cancel"]
    q.ack.assert_not_awaited()
    q.release.assert_not_awaited()


@pytest.mark.parametrize("reply", [False, None, 1, "yes"])
async def test_bad_or_lost_ack_never_releases(reply):
    q, _, worker = setup(handler)
    q.ack.return_value = reply
    with pytest.raises(RedisLeaseWorkerError):
        await worker.run_once()
    q.release.assert_not_awaited()


async def test_claim_and_ack_failures_are_redacted_and_unknown():
    q, _, worker = setup(handler)
    q.claim.side_effect = OSError("private secret")
    with pytest.raises(
        RedisLeaseWorkerError, match="claim failed; outcome unknown"
    ) as error:
        await worker.run_once()
    assert "private" not in str(error.value)
    q.claim.side_effect = None
    q.ack.side_effect = OSError("private secret")
    with pytest.raises(
        RedisLeaseWorkerError, match="acknowledgement failed; outcome unknown"
    ) as error:
        await worker.run_once()
    assert "private" not in str(error.value)
    q.release.assert_not_awaited()


async def test_initial_renew_and_handler_overlap_prevented():
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow_claim(*args, **kwargs):
        entered.set()
        await release.wait()

    q, _, worker = setup(handler)
    q.claim.side_effect = slow_claim
    task = asyncio.create_task(worker.run_once())
    await asyncio.wait_for(entered.wait(), 1)
    with pytest.raises(RedisLeaseWorkerError, match="already active"):
        await worker.run_once()
    release.set()
    assert await task is False


async def test_different_event_loop_is_rejected():
    q, _, worker = setup(handler)
    q.claim.return_value = None
    await worker.run_once()

    def other_loop():
        return asyncio.run(worker.run_once())

    with pytest.raises(RedisLeaseWorkerError, match="different event loop"):
        await asyncio.to_thread(other_loop)


async def test_partial_task_creation_is_joined_and_sanitized(monkeypatch):
    q, _, worker = setup(handler)
    original = asyncio.create_task
    tasks = []

    def make(coro, *args, **kwargs):
        if len(tasks) == 2:
            raise RuntimeError("private factory details")
        task = original(coro, *args, **kwargs)
        tasks.append(task)
        return task

    monkeypatch.setattr(asyncio, "create_task", make)
    with pytest.raises(RedisLeaseWorkerError, match="Could not start") as error:
        await worker.run_once()
    assert "private" not in str(error.value)
    assert len(tasks) == 2
    assert all(task.done() for task in tasks)
    q.ack.assert_not_awaited()
    q.release.assert_not_awaited()


async def test_renew_in_flight_must_resolve_before_ack():
    entered, release = asyncio.Event(), asyncio.Event()

    async def handle(delivery):
        await entered.wait()

    q, _, worker = setup(handle, interval=5, timeout=100)
    # Synchronize the handler with the second renewal, not the initial one.
    entered.clear()
    calls = 0

    async def blocked_renew(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return 456
        entered.set()
        await release.wait()
        return None

    q.renew.side_effect = blocked_renew
    task = asyncio.create_task(worker.run_once())
    await asyncio.wait_for(entered.wait(), 1)
    await asyncio.sleep(0)
    assert not task.done()
    q.ack.assert_not_awaited()
    release.set()
    with pytest.raises(RedisLeaseLostError):
        await task
    q.ack.assert_not_awaited()


async def test_public_exports():
    from quadkit.tasks import RedisLeaseHandlerError as HandlerError
    from quadkit.tasks import RedisLeaseLostError as LostError
    from quadkit.tasks import RedisLeaseWorker as Worker
    from quadkit.tasks import RedisLeaseWorkerError as WorkerError

    assert Worker is RedisLeaseWorker
    assert WorkerError is RedisLeaseWorkerError
    assert LostError is RedisLeaseLostError
    assert HandlerError is RedisLeaseHandlerError


@pytest.mark.parametrize("stage", ["claim", "renew", "ack"])
async def test_cancellation_at_io_boundary_never_releases(stage):
    entered = asyncio.Event()

    async def blocked(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    q, _, runner = setup(handler)
    getattr(q, stage).side_effect = blocked
    task = asyncio.create_task(runner.run_once())
    await asyncio.wait_for(entered.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    q.release.assert_not_awaited()
    if stage != "ack":
        q.ack.assert_not_awaited()


async def test_simultaneous_handler_and_heartbeat_completion_fails_closed():
    q, _, runner = setup(handler)

    async def completed(delivery, stop, children):
        return None

    runner._heartbeat = completed
    with pytest.raises(RedisLeaseLostError, match="stopped unexpectedly"):
        await runner.run_once()
    q.ack.assert_not_awaited()


async def test_malformed_claim_does_not_run_handler():
    q, _, runner = setup(handler)
    q.claim.return_value = object()
    with pytest.raises(RedisLeaseWorkerError, match="Invalid lease delivery"):
        await runner.run_once()
    q.renew.assert_not_awaited()
    q.ack.assert_not_awaited()


async def test_initial_timed_out_renewal_cannot_suppress_timeout_and_start_handler():
    entered, cancelled, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = []

    async def handle(delivery):
        calls.append(delivery)

    async def resistant(*args, **kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            await finish.wait()
            return 456

    q, _, runner = setup(handle, interval=5, timeout=10)
    q.renew.side_effect = resistant
    task = asyncio.create_task(runner.run_once())
    await asyncio.wait_for(entered.wait(), 1)
    await asyncio.wait_for(cancelled.wait(), 1)
    assert not task.done()  # renewal remains owned until its cleanup finishes
    assert calls == []
    with pytest.raises(RedisLeaseWorkerError, match="already active"):
        await runner.run_once()
    finish.set()
    with pytest.raises(RedisLeaseLostError, match="timed out"):
        await task
    assert calls == []
    q.ack.assert_not_awaited()


async def test_periodic_timeout_cancels_handler_before_resistant_renewal_finishes():
    handling, stopped, renewing, cancelled, finish = (asyncio.Event() for _ in range(5))

    async def handle(delivery):
        handling.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    calls = 0

    async def resistant(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return 456
        renewing.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            await finish.wait()
            raise OSError("late private error")

    q, _, runner = setup(handle, interval=5, timeout=10)
    q.renew.side_effect = resistant
    task = asyncio.create_task(runner.run_once())
    await asyncio.wait_for(handling.wait(), 1)
    await asyncio.wait_for(renewing.wait(), 1)
    await asyncio.wait_for(stopped.wait(), 1)
    await asyncio.wait_for(cancelled.wait(), 1)
    assert not task.done()
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    finish.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    q.ack.assert_not_awaited()
    q.release.assert_not_awaited()


async def test_renewal_after_deadline_is_not_accepted_even_when_done(monkeypatch):
    q, _, runner = setup(handler, interval=5, timeout=20)
    real_wait = asyncio.wait

    async def late_wait(*args, **kwargs):
        result = await real_wait(*args, **kwargs)
        await asyncio.sleep(0.03)
        return result

    monkeypatch.setattr(asyncio, "wait", late_wait)
    with pytest.raises(RedisLeaseLostError, match="timed out"):
        await runner.run_once()
    q.ack.assert_not_awaited()


async def test_self_cancelled_renewal_is_lease_loss_not_parent_cancellation():
    q, _, runner = setup(handler)

    async def cancelled(*args, **kwargs):
        raise asyncio.CancelledError

    q.renew.side_effect = cancelled
    with pytest.raises(RedisLeaseLostError, match="cancelled; outcome unknown"):
        await runner.run_once()
    q.ack.assert_not_awaited()


async def test_claim_swallows_cancellation_cannot_start_handler():
    started = asyncio.Event()
    handled = []

    async def handle(delivery):
        handled.append(delivery)

    q, delivery, runner = setup(handle)

    async def claim(*args, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return delivery

    q.claim.side_effect = claim
    task = asyncio.create_task(runner.run_once())
    await asyncio.wait_for(started.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert handled == []
    q.renew.assert_not_awaited()
    q.ack.assert_not_awaited()


async def test_handler_swallows_own_cancellation_cannot_ack():
    async def handle(delivery):
        asyncio.current_task().cancel()
        try:
            await asyncio.sleep(0)
        except asyncio.CancelledError:
            return

    q, _, runner = setup(handle)
    with pytest.raises(asyncio.CancelledError):
        await runner.run_once()
    q.ack.assert_not_awaited()


async def test_renewal_swallows_own_cancellation_cannot_start_handler():
    handled = []

    async def handle(delivery):
        handled.append(delivery)

    async def renew(*args, **kwargs):
        asyncio.current_task().cancel()
        try:
            await asyncio.sleep(0)
        except asyncio.CancelledError:
            return 456

    q, _, runner = setup(handle)
    q.renew.side_effect = renew
    with pytest.raises(RedisLeaseLostError):
        await runner.run_once()
    assert handled == []
    q.ack.assert_not_awaited()


async def test_ack_swallows_cancellation_does_not_report_success():
    started = asyncio.Event()

    async def ack(*args, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return True  # a committed acknowledgement cannot be ruled out

    q, _, runner = setup(handler)
    q.ack.side_effect = ack
    task = asyncio.create_task(runner.run_once())
    await asyncio.wait_for(started.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    q.release.assert_not_awaited()


@pytest.mark.parametrize("stage", ["claim", "ack"])
async def test_worker_preserves_cancel_when_io_swallows_then_raises(stage):
    entered = asyncio.Event()
    q, _, runner = setup(handler)

    async def swallowed(*args, **kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise OSError("private after cancellation") from None

    getattr(q, stage).side_effect = swallowed
    task = asyncio.create_task(runner.run_once())
    await asyncio.wait_for(entered.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    q.release.assert_not_awaited()


async def test_worker_preserves_handler_self_cancel_followed_by_error():
    async def self_cancel(delivery):
        asyncio.current_task().cancel()
        try:
            await asyncio.sleep(0)
        except asyncio.CancelledError:
            raise OSError("private after cancellation") from None

    q, _, runner = setup(self_cancel)
    with pytest.raises(asyncio.CancelledError):
        await runner.run_once()
    q.ack.assert_not_awaited()
