"""Live PostgreSQL lease-worker renewal, recovery and cancellation tests."""

# ruff: noqa: D103 — scenario names describe the tests

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import os
from uuid import uuid4

import pytest

from quadkit.tasks import (
    PostgresLeaseHandlerError,
    PostgresLeaseLostError,
    PostgresLeaseQueue,
    PostgresLeaseWorker,
    PostgresLeaseWorkerError,
    install_postgres_lease_queue,
)

asyncpg = pytest.importorskip("asyncpg")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("QUADKIT_TEST_POSTGRES_URL"),
        reason="QUADKIT_TEST_POSTGRES_URL is required",
    ),
]


@asynccontextmanager
async def worker_fixture():
    url = os.environ["QUADKIT_TEST_POSTGRES_URL"]
    suffix = uuid4().hex
    args = {
        "tasks_table": f"worker_tasks_{suffix}",
        "metadata_table": f"worker_meta_{suffix}",
        "queue_id": uuid4(),
    }
    admin, first, second = [await asyncpg.connect(url) for _ in range(3)]
    try:
        await install_postgres_lease_queue(admin, **args)
        yield (
            admin,
            PostgresLeaseQueue(first, **args),
            PostgresLeaseQueue(second, **args),
            args,
        )
    finally:
        await first.close()
        await second.close()
        await admin.execute(f'DROP TABLE IF EXISTS "{args["tasks_table"]}"')
        await admin.execute(f'DROP TABLE IF EXISTS "{args["metadata_table"]}"')
        await admin.close()


def make_worker(queue, handler, *, lease=800, interval=100, timeout=250):
    return PostgresLeaseWorker(
        queue,
        handler,
        lease_ms=lease,
        renew_interval_ms=interval,
        renew_timeout_ms=timeout,
    )


async def test_renewals_keep_task_owned_and_ack_uses_latest_receipt():
    async with worker_fixture() as (_, queue, observer, _):
        task_id, claim_id = uuid4(), uuid4()
        await queue.enqueue(task_id, {"nested": [1]})
        entered, release = asyncio.Event(), asyncio.Event()
        captured = []

        async def handle(delivery):
            captured.append(delivery)
            delivery.payload["nested"].append(2)
            entered.set()
            await release.wait()

        task = asyncio.create_task(make_worker(queue, handle).run_once(claim_id))
        await asyncio.wait_for(entered.wait(), 3)
        try:
            await asyncio.sleep(1.0)  # exceeds one lease while heartbeats run
            assert await observer.claim(uuid4(), lease_ms=5000) is None
            assert not await observer.ack(captured[0])  # old deadline is fenced
            assert (await observer.inspect(task_id)).payload == {"nested": [1]}
        finally:
            release.set()
        assert await asyncio.wait_for(task, 3)
        assert (await observer.inspect(task_id)).state == "completed"


async def test_handler_failure_leaves_delivery_and_retry_can_duplicate_effects():
    async with worker_fixture() as (_, queue, observer, _):
        task_id = uuid4()
        await queue.enqueue(task_id, {})
        effects = []

        async def fail(delivery):
            effects.append("effect")
            raise ValueError("private error")

        with pytest.raises(PostgresLeaseHandlerError) as exc:
            await make_worker(
                queue, fail, lease=400, interval=50, timeout=100
            ).run_once(uuid4())
        assert "private" not in str(exc.value)
        assert (await observer.inspect(task_id)).state == "leased"
        await asyncio.sleep(0.5)

        async def retry(delivery):
            effects.append("effect")

        assert await make_worker(queue, retry).run_once(uuid4())
        assert effects == ["effect", "effect"]
        assert (await observer.inspect(task_id)).state == "completed"


async def test_delayed_claim_result_does_not_start_an_expired_handler():
    async with worker_fixture() as (_, queue, observer, _):
        task_id = uuid4()
        await queue.enqueue(task_id, {})
        original = queue.claim

        async def delayed(claim_id, *, lease_ms):
            result = await original(claim_id, lease_ms=lease_ms)
            await asyncio.sleep(0.5)
            return result

        queue.claim = delayed
        calls = []

        async def handler(delivery):
            calls.append(delivery.task_id)

        with pytest.raises(PostgresLeaseLostError):
            await make_worker(
                queue, handler, lease=400, interval=50, timeout=100
            ).run_once(uuid4())
        assert calls == []
        assert (await observer.inspect(task_id)).state == "expired"
        queue.claim = original
        assert await make_worker(queue, handler).run_once(uuid4())
        assert calls == [task_id]


async def test_lost_renewal_cancels_running_handler():
    async with worker_fixture() as (admin, queue, observer, args):
        task_id = uuid4()
        await queue.enqueue(task_id, {})
        started, stopped = asyncio.Event(), asyncio.Event()

        async def handle(delivery):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        running = asyncio.create_task(make_worker(queue, handle).run_once(uuid4()))
        await asyncio.wait_for(started.wait(), 3)
        # Privileged interference is explicitly outside the supported deployment.
        await admin.execute(
            f'UPDATE "{args["tasks_table"]}" SET deadline=clock_timestamp() WHERE task_id=$1',
            task_id,
        )
        with pytest.raises(PostgresLeaseLostError):
            await asyncio.wait_for(running, 3)
        assert stopped.is_set()
        assert (await observer.inspect(task_id)).state == "expired"


async def test_lost_ack_reply_is_unknown_but_completed_tombstone_remains():
    async with worker_fixture() as (_, queue, observer, _):
        task_id, claim_id = uuid4(), uuid4()
        await queue.enqueue(task_id, {})
        ack = queue.ack

        async def lost(delivery):
            await ack(delivery)
            raise OSError("private backend detail")

        queue.ack = lost
        effects = []

        async def handle(delivery):
            effects.append(delivery.task_id)

        with pytest.raises(
            PostgresLeaseWorkerError, match="acknowledgement failed; outcome unknown"
        ) as exc:
            await make_worker(queue, handle).run_once(claim_id)
        assert "private" not in str(exc.value)
        assert effects == [task_id]
        assert (await observer.inspect(task_id)).state == "completed"
        assert await observer.inspect_claim(claim_id) is None
        assert not await observer.enqueue(task_id, {})


async def test_swallowed_cancellation_after_claim_never_starts_handler():
    async with worker_fixture() as (_, queue, observer, _):
        task_id, claim_id = uuid4(), uuid4()
        await queue.enqueue(task_id, {})
        entered = asyncio.Event()
        claim = queue.claim
        effects = []

        async def swallowed(token, *, lease_ms):
            result = await claim(token, lease_ms=lease_ms)
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return result

        async def handle(delivery):
            effects.append(delivery.task_id)

        queue.claim = swallowed
        running = asyncio.create_task(make_worker(queue, handle).run_once(claim_id))
        await asyncio.wait_for(entered.wait(), 3)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        assert effects == []
        assert (await observer.inspect_claim(claim_id)).task_id == task_id


async def test_swallowed_cancellation_after_committed_ack_is_not_success():
    async with worker_fixture() as (_, queue, observer, _):
        task_id = uuid4()
        await queue.enqueue(task_id, {})
        entered = asyncio.Event()
        ack = queue.ack

        async def swallowed(delivery):
            result = await ack(delivery)
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return result

        async def handle(delivery):
            return None

        queue.ack = swallowed
        running = asyncio.create_task(make_worker(queue, handle).run_once(uuid4()))
        await asyncio.wait_for(entered.wait(), 3)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        assert (await observer.inspect(task_id)).state == "completed"


async def test_heartbeat_in_flight_finishes_before_acknowledgement():
    async with worker_fixture() as (_, queue, observer, _):
        task_id = uuid4()
        await queue.enqueue(task_id, {})
        entered, allow_renewal, handler_done = (
            asyncio.Event(),
            asyncio.Event(),
            asyncio.Event(),
        )
        original = queue.renew
        calls = 0

        async def delayed(delivery, *, lease_ms):
            nonlocal calls
            calls += 1
            result = await original(delivery, lease_ms=lease_ms)
            if calls == 2:
                entered.set()
                await allow_renewal.wait()
            return result

        async def handle(delivery):
            await entered.wait()
            handler_done.set()

        queue.renew = delayed
        running = asyncio.create_task(
            make_worker(queue, handle, lease=1200, interval=50, timeout=500).run_once(
                uuid4()
            )
        )
        try:
            await asyncio.wait_for(handler_done.wait(), 3)
            assert not running.done()
        finally:
            allow_renewal.set()
        assert await asyncio.wait_for(running, 3)
        assert (await observer.inspect(task_id)).state == "completed"


async def test_timed_out_committed_renewal_cancels_handler_and_joins_io():
    async with worker_fixture() as (_, queue, observer, _):
        task_id = uuid4()
        await queue.enqueue(task_id, {})
        handling, committed, stopped, cancelled, finish = (
            asyncio.Event() for _ in range(5)
        )
        original = queue.renew
        calls = 0

        async def delayed(delivery, *, lease_ms):
            nonlocal calls
            calls += 1
            result = await original(delivery, lease_ms=lease_ms)
            if calls > 1:
                committed.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    await finish.wait()
            return result

        async def handle(delivery):
            handling.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        queue.renew = delayed
        running = asyncio.create_task(
            make_worker(queue, handle, lease=1000, interval=50, timeout=150).run_once(
                uuid4()
            )
        )
        try:
            await asyncio.wait_for(handling.wait(), 3)
            await asyncio.wait_for(committed.wait(), 3)
            await asyncio.wait_for(stopped.wait(), 3)
            await asyncio.wait_for(cancelled.wait(), 3)
            assert not running.done()
            assert (await observer.inspect(task_id)).state == "leased"
        finally:
            finish.set()
        with pytest.raises(PostgresLeaseLostError, match="timed out"):
            await asyncio.wait_for(running, 3)


async def test_worker_rejects_overlapping_calls_and_bad_claim_id():
    async with worker_fixture() as (_, queue, observer, _):
        task_id = uuid4()
        await queue.enqueue(task_id, {})
        entered, release = asyncio.Event(), asyncio.Event()

        async def handle(delivery):
            entered.set()
            await release.wait()

        worker = make_worker(queue, handle)
        with pytest.raises(ValueError, match="UUID version 4"):
            await worker.run_once("invalid")
        assert (await observer.inspect(task_id)).state == "pending"
        running = asyncio.create_task(worker.run_once(uuid4()))
        await asyncio.wait_for(entered.wait(), 3)
        try:
            with pytest.raises(PostgresLeaseWorkerError, match="already active"):
                await worker.run_once(uuid4())
        finally:
            release.set()
        assert await asyncio.wait_for(running, 3)


async def test_malformed_renewal_reply_stops_before_handler_and_redacts():
    from dataclasses import replace

    async with worker_fixture() as (_, queue, observer, _):
        task_id, claim_id = uuid4(), uuid4()
        await queue.enqueue(task_id, {})
        original = queue.renew

        async def malformed(delivery, *, lease_ms):
            result = await original(delivery, lease_ms=lease_ms)
            return replace(result, deadline="private malformed deadline")

        called = []

        async def handle(delivery):
            called.append(delivery.task_id)

        queue.renew = malformed
        with pytest.raises(PostgresLeaseLostError, match="renewal unconfirmed") as exc:
            await make_worker(queue, handle).run_once(claim_id)
        assert "private" not in str(exc.value)
        assert called == []
        assert (await observer.inspect_claim(claim_id)).task_id == task_id


@pytest.mark.parametrize("phase", ["claim", "ack"])
async def test_swallowed_cancellation_followed_by_error_remains_cancelled(phase):
    async with worker_fixture() as (_, queue, observer, _):
        task_id, claim_id = uuid4(), uuid4()
        await queue.enqueue(task_id, {})
        entered = asyncio.Event()
        original = getattr(queue, phase)

        async def swallowed(*args, **kwargs):
            await original(*args, **kwargs)
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                raise OSError("private after cancellation") from None

        setattr(queue, phase, swallowed)
        effects = []

        async def handle(delivery):
            effects.append(delivery.task_id)

        running = asyncio.create_task(make_worker(queue, handle).run_once(claim_id))
        await asyncio.wait_for(entered.wait(), 3)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        state = await observer.inspect(task_id)
        assert state.state == ("leased" if phase == "claim" else "completed")
        assert effects == ([] if phase == "claim" else [task_id])


async def test_repeated_cancellation_waits_for_handler_cleanup():
    async with worker_fixture() as (_, queue, observer, _):
        task_id = uuid4()
        await queue.enqueue(task_id, {})
        entered, cleaning, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def handle(delivery):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cleaning.set()
                await finish.wait()

        running = asyncio.create_task(make_worker(queue, handle).run_once(uuid4()))
        await asyncio.wait_for(entered.wait(), 3)
        running.cancel()
        await asyncio.wait_for(cleaning.wait(), 3)
        running.cancel()
        assert not running.done()
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(running, 3)
        assert (await observer.inspect(task_id)).state in ("leased", "expired")


@pytest.mark.parametrize("bad_result", [1, "private", True])
async def test_handler_must_return_none_and_is_not_acknowledged(bad_result):
    async with worker_fixture() as (_, queue, observer, _):
        task_id = uuid4()
        await queue.enqueue(task_id, {})

        async def handle(delivery):
            return bad_result

        with pytest.raises(PostgresLeaseHandlerError):
            await make_worker(queue, handle).run_once(uuid4())
        assert (await observer.inspect(task_id)).state == "leased"


async def test_empty_queue_and_constructor_validation():
    async with worker_fixture() as (_, queue, _, _):

        async def handle(delivery):
            raise AssertionError("must not run")

        assert not await make_worker(queue, handle).run_once(uuid4())
        with pytest.raises(ValueError, match="shorter than lease"):
            make_worker(queue, handle, lease=300, interval=100, timeout=200)
        with pytest.raises(TypeError, match="PostgresLeaseQueue"):
            make_worker(object(), handle)
        with pytest.raises(TypeError, match="callable"):
            make_worker(queue, None)


async def test_malformed_claim_never_starts_handler():
    async with worker_fixture() as (_, queue, observer, _):
        task_id, claim_id = uuid4(), uuid4()
        await queue.enqueue(task_id, {})
        original = queue.claim
        calls = []

        async def malformed(token, *, lease_ms):
            await original(token, lease_ms=lease_ms)
            return "private malformed receipt"

        async def handle(delivery):
            calls.append(delivery.task_id)

        queue.claim = malformed
        with pytest.raises(
            PostgresLeaseWorkerError, match="Invalid lease delivery"
        ) as exc:
            await make_worker(queue, handle).run_once(claim_id)
        assert "private" not in str(exc.value)
        assert not calls
        assert (await observer.inspect_claim(claim_id)).task_id == task_id


async def test_heartbeat_task_creation_failure_cleans_up_handler(monkeypatch):
    async with worker_fixture() as (_, queue, observer, _):
        task_id = uuid4()
        await queue.enqueue(task_id, {})
        calls = 0
        original = asyncio.create_task

        def fail_third(coro, *args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 3:
                raise RuntimeError("private task factory error")
            return original(coro, *args, **kwargs)

        async def handle(delivery):
            raise AssertionError("must not run")

        monkeypatch.setattr(asyncio, "create_task", fail_third)
        with pytest.raises(PostgresLeaseWorkerError, match="Could not start") as exc:
            await make_worker(queue, handle).run_once(uuid4())
        assert "private" not in str(exc.value)
        assert (await observer.inspect(task_id)).state == "leased"


async def test_initial_renewal_expiring_while_locked_never_starts_handler():
    async with worker_fixture() as (admin, queue, observer, args):
        task_id = uuid4()
        await queue.enqueue(task_id, {})
        original_claim = queue.claim
        claimed, continue_claim = asyncio.Event(), asyncio.Event()
        deliveries = []
        calls = []

        async def delayed_claim(claim_id, *, lease_ms):
            delivery = await original_claim(claim_id, lease_ms=lease_ms)
            deliveries.append(delivery)
            claimed.set()
            await continue_claim.wait()
            return delivery

        async def handler(delivery):
            calls.append(delivery.task_id)

        queue.claim = delayed_claim
        runner = make_worker(queue, handler, lease=4000, interval=200, timeout=2500)
        task = asyncio.create_task(runner.run_once(uuid4()))
        transaction = admin.transaction()
        started = False
        try:
            await asyncio.wait_for(claimed.wait(), 5)
            delivery = deliveries[0]
            await transaction.start()
            started = True
            await admin.fetchrow(
                f'SELECT task_id FROM "{args["tasks_table"]}" WHERE task_id=$1 FOR UPDATE',
                task_id,
            )
            # Leave enough of the renewal timeout to observe expiry while blocked.
            await admin.execute(
                "SELECT pg_sleep(GREATEST(0, extract(epoch from ($1::timestamptz - clock_timestamp())) - 1.2))",
                delivery.deadline,
            )
            continue_claim.set()

            async def wait_for_lock():
                while not await admin.fetchval(
                    "SELECT cardinality(pg_blocking_pids($1)) > 0",
                    queue._connection.get_server_pid(),
                ):
                    if task.done():
                        raise AssertionError("worker did not wait for row lock")
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(wait_for_lock(), 3)
            assert await admin.fetchval(
                "SELECT clock_timestamp() < $1::timestamptz", delivery.deadline
            )
            await admin.execute(
                "SELECT pg_sleep(GREATEST(0, extract(epoch from ($1::timestamptz - clock_timestamp())) + 0.05))",
                delivery.deadline,
            )
            await transaction.rollback()
            started = False
            with pytest.raises(PostgresLeaseLostError):
                await asyncio.wait_for(task, 3)
            assert calls == []
            assert (await observer.inspect(task_id)).state == "expired"
            replacement = await observer.claim(uuid4(), lease_ms=10000)
            assert replacement is not None
            assert await observer.ack(replacement)
        finally:
            continue_claim.set()
            if started:
                await transaction.rollback()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
