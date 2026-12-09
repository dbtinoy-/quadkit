"""Real Redis lease-worker renewal, recovery and ambiguous settlement."""

# ruff: noqa: D103

import asyncio
import os
from uuid import uuid4

import pytest
import pytest_asyncio

redis = pytest.importorskip("redis.asyncio")
from quadkit.tasks.backends.redis_lease import RedisLeaseQueue
from quadkit.tasks.execution.redis_lease_worker import (
    RedisLeaseHandlerError,
    RedisLeaseLostError,
    RedisLeaseWorker,
    RedisLeaseWorkerError,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest_asyncio.fixture
async def queue():
    url = os.environ.get("QUADKIT_TEST_REDIS_URL")
    if not url:
        pytest.skip("QUADKIT_TEST_REDIS_URL is required")
    client = redis.from_url(url)
    q = RedisLeaseQueue(client, f"worker-{uuid4().hex}", uuid4())
    await q.initialize()
    try:
        yield q, client
    finally:
        await client.delete(*q._keys)
        await client.aclose()


def worker(queue, handler, *, lease=250, interval=30, timeout=80):
    return RedisLeaseWorker(
        queue,
        handler,
        lease_ms=lease,
        renew_interval_ms=interval,
        renew_timeout_ms=timeout,
    )


async def test_renewal_prevents_other_claim_during_slow_handler(queue):
    q, _ = queue
    await q.enqueue("work", {"values": [1]})
    entered, release = asyncio.Event(), asyncio.Event()
    seen = []

    async def handle(item):
        seen.append(item.payload)
        entered.set()
        await release.wait()

    runner = worker(q, handle)
    task = asyncio.create_task(runner.run_once())
    await asyncio.wait_for(entered.wait(), 2)
    await asyncio.sleep(0.38)  # longer than one lease, while renewals continue
    assert await q.claim(lease_ms=1000) is None
    release.set()
    assert await task is True
    assert await q.claim(lease_ms=1000) is None
    assert seen == [{"values": [1]}]


async def test_failed_handler_leaves_delivery_for_expiry_and_restart(queue):
    q, _ = queue
    effects = []
    await q.enqueue("work", {})

    async def failing(item):
        effects.append("effect")
        raise ValueError("private details")

    with pytest.raises(RedisLeaseHandlerError) as error:
        await worker(q, failing, lease=100, interval=20, timeout=30).run_once()
    assert "private" not in str(error.value)
    assert await q.claim(lease_ms=1000) is None
    await asyncio.sleep(0.14)

    async def retry(item):
        effects.append("effect")

    assert await worker(q, retry).run_once() is True
    assert effects == ["effect", "effect"]
    assert await q.claim(lease_ms=1000) is None


async def test_delayed_claim_response_detects_expired_lease_before_handler(queue):
    q, _ = queue
    await q.enqueue("work", {})
    claim = q.claim

    async def delayed(*, lease_ms):
        item = await claim(lease_ms=lease_ms)
        await asyncio.sleep(0.14)
        return item

    q.claim = delayed
    calls = []

    async def handle(item):
        calls.append(item.task_id)

    with pytest.raises(RedisLeaseLostError):
        await worker(q, handle, lease=100, interval=20, timeout=30).run_once()
    assert calls == []
    q.claim = claim
    assert await worker(q, handle).run_once() is True
    assert calls == ["work"]


async def test_lost_renewal_cancels_handler_and_new_receipt_can_take_over(queue):
    q, client = queue
    await q.enqueue("work", {})
    started, stopped = asyncio.Event(), asyncio.Event()

    async def slow(item):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    task = asyncio.create_task(worker(q, slow).run_once())
    await asyncio.wait_for(started.wait(), 2)
    # Simulate privileged interference; production deployments must forbid it.
    await client.hset(q._keys[2], "work", str(uuid4()))
    with pytest.raises(RedisLeaseLostError):
        await asyncio.wait_for(task, 2)
    assert stopped.is_set()
    await client.zadd(q._keys[3], {"work": 0})
    calls = []

    async def recovered(item):
        calls.append(item.task_id)

    assert await worker(q, recovered).run_once() is True
    assert calls == ["work"]


async def test_lost_ack_reply_does_not_requeue_committed_completion(queue):
    q, _ = queue
    await q.enqueue("work", {})
    ack = q.ack

    async def lost(task_id, receipt):
        await ack(task_id, receipt)
        raise OSError("private")

    q.ack = lost

    async def completed(item):
        return None

    with pytest.raises(
        RedisLeaseWorkerError, match="acknowledgement failed; outcome unknown"
    ) as error:
        await worker(q, completed).run_once()
    assert "private" not in str(error.value)
    q.ack = ack
    assert await q.claim(lease_ms=1000) is None


async def test_cancellation_after_claim_commit_recovers_after_expiry(queue):
    q, _ = queue
    await q.enqueue("work", {})
    entered = asyncio.Event()
    claim = q.claim

    async def lost(*, lease_ms):
        await claim(lease_ms=lease_ms)
        entered.set()
        await asyncio.Event().wait()

    q.claim = lost
    calls = []

    async def handle(item):
        calls.append(item.task_id)

    task = asyncio.create_task(
        worker(q, handle, lease=100, interval=20, timeout=30).run_once()
    )
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert calls == []
    q.claim = claim
    assert await q.claim(lease_ms=1000) is None
    await asyncio.sleep(0.14)
    assert await worker(q, handle).run_once() is True
    assert calls == ["work"]


async def test_cancellation_after_ack_commit_has_unknown_outcome(queue):
    q, _ = queue
    await q.enqueue("work", {})
    entered = asyncio.Event()
    ack = q.ack

    async def lost(task_id, receipt):
        await ack(task_id, receipt)
        entered.set()
        await asyncio.Event().wait()

    q.ack = lost
    calls = []

    async def handle(item):
        calls.append(item.task_id)

    task = asyncio.create_task(worker(q, handle).run_once())
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    q.ack = ack
    assert calls == ["work"]
    assert await q.claim(lease_ms=1000) is None


async def test_committed_but_delayed_renewal_timeout_stops_handler_and_joins_io(queue):
    q, _ = queue
    await q.enqueue("work", {})
    handling, committed, stopped, cancelled, finish = (
        asyncio.Event() for _ in range(5)
    )
    original = q.renew
    count = 0

    async def delayed(task_id, receipt, *, lease_ms):
        nonlocal count
        count += 1
        result = await original(task_id, receipt, lease_ms=lease_ms)
        if count > 1:
            committed.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                await finish.wait()
        return result

    async def handle(item):
        handling.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    q.renew = delayed
    task = asyncio.create_task(
        worker(q, handle, lease=250, interval=20, timeout=30).run_once()
    )
    try:
        await asyncio.wait_for(handling.wait(), 2)
        await asyncio.wait_for(committed.wait(), 2)
        await asyncio.wait_for(stopped.wait(), 2)
        await asyncio.wait_for(cancelled.wait(), 2)
        assert not task.done()
        assert await q.claim(lease_ms=1000) is None
    finally:
        finish.set()
    with pytest.raises(RedisLeaseLostError, match="timed out"):
        await task
    q.renew = original
    await asyncio.sleep(0.28)
    recovered = []

    async def retry(item):
        recovered.append(item.task_id)

    assert await worker(q, retry).run_once() is True
    assert recovered == ["work"]


async def test_swallowed_claim_cancellation_preserves_recovery_boundary(queue):
    q, _ = queue
    await q.enqueue("work", {})
    committed = asyncio.Event()
    claim = q.claim
    effects = []

    async def swallowing(*, lease_ms):
        delivery = await claim(lease_ms=lease_ms)
        committed.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return delivery

    async def handle(item):
        effects.append(item.task_id)

    q.claim = swallowing
    running = asyncio.create_task(
        worker(q, handle, lease=100, interval=20, timeout=30).run_once()
    )
    await asyncio.wait_for(committed.wait(), 2)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert effects == []
    q.claim = claim
    await asyncio.sleep(0.15)
    assert await worker(q, handle).run_once()
    assert effects == ["work"]


async def test_swallowed_ack_cancellation_reports_unknown_after_commit(queue):
    q, _ = queue
    await q.enqueue("work", {})
    committed = asyncio.Event()
    ack = q.ack
    effects = []

    async def swallowing(task_id, receipt):
        result = await ack(task_id, receipt)
        committed.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return result

    async def handle(item):
        effects.append(item.task_id)

    q.ack = swallowing
    running = asyncio.create_task(worker(q, handle).run_once())
    await asyncio.wait_for(committed.wait(), 2)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    q.ack = ack
    assert effects == ["work"]
    assert await q.claim(lease_ms=1000) is None
