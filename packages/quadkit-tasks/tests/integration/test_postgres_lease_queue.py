"""Live PostgreSQL lease queue claims, expiry, recovery and cancellation."""

# ruff: noqa: D103 — the test names describe the scenarios

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import os
from uuid import uuid4

import pytest

from quadkit.tasks import PostgresLeaseQueue, install_postgres_lease_queue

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
async def queue_fixture():
    url = os.environ["QUADKIT_TEST_POSTGRES_URL"]
    suffix = uuid4().hex
    tasks, metadata = f"lease_tasks_{suffix}", f"lease_meta_{suffix}"
    queue_id = uuid4()
    admin, first, second = [await asyncpg.connect(url) for _ in range(3)]
    args = {"tasks_table": tasks, "metadata_table": metadata, "queue_id": queue_id}
    try:
        await install_postgres_lease_queue(admin, **args)
        yield admin, first, second, args
    finally:
        await first.close()
        await second.close()
        await admin.execute(f'DROP TABLE IF EXISTS "{tasks}"')
        await admin.execute(f'DROP TABLE IF EXISTS "{metadata}"')
        await admin.close()


async def test_competing_claims_tombstone_and_stale_receipt():
    async with queue_fixture() as (_, first, second, args):
        a, b = PostgresLeaseQueue(first, **args), PostgresLeaseQueue(second, **args)
        task_id = uuid4()
        assert await a.enqueue(task_id, {"nested": {"answer": 1}})
        assert not await b.enqueue(task_id, {"different": True})
        claims = await asyncio.gather(
            a.claim(uuid4(), lease_ms=30000), b.claim(uuid4(), lease_ms=30000)
        )
        delivery = next(item for item in claims if item is not None)
        assert sum(item is not None for item in claims) == 1
        assert delivery.task_id == task_id
        delivery.payload["nested"]["answer"] = 9
        assert (await b.inspect(task_id)).payload == {"nested": {"answer": 1}}
        assert await b.ack(delivery)
        assert not await a.ack(delivery)
        assert not await a.release(delivery)
        assert (await a.inspect(task_id)).state == "completed"
        assert not await a.enqueue(task_id, {"reuse": True})
        assert await b.claim(uuid4(), lease_ms=1000) is None


async def test_expiry_reclaim_and_version_sensitive_renewal():
    async with queue_fixture() as (_, first, second, args):
        a, b = PostgresLeaseQueue(first, **args), PostgresLeaseQueue(second, **args)
        task_id, first_claim = uuid4(), uuid4()
        await a.enqueue(task_id, {"kind": "work"})
        first_delivery = await a.claim(first_claim, lease_ms=300)
        assert first_delivery is not None
        await asyncio.sleep(0.4)
        assert (await b.inspect(task_id)).state == "expired"
        assert (await b.inspect_claim(first_claim)).task_id == task_id
        assert not await a.ack(first_delivery)
        next_claim = uuid4()
        replacement = await b.claim(next_claim, lease_ms=20000)
        assert replacement is not None
        assert replacement.generation == first_delivery.generation + 1
        assert await a.inspect_claim(first_claim) is None
        assert not await a.release(first_delivery)
        renewed = await b.renew(replacement, lease_ms=20000)
        assert renewed is not None
        assert renewed.deadline > replacement.deadline
        assert not await b.ack(replacement)
        assert await b.renew(replacement, lease_ms=20000) is None
        assert await a.ack(renewed)


async def test_priority_release_and_unique_active_claim():
    async with queue_fixture() as (_, first, second, args):
        a, b = PostgresLeaseQueue(first, **args), PostgresLeaseQueue(second, **args)
        low, high = uuid4(), uuid4()
        await a.enqueue(low, {"name": "low"}, priority=1)
        await a.enqueue(high, {"name": "high"}, priority=20)
        token = uuid4()
        delivery = await a.claim(token, lease_ms=30000)
        assert delivery.task_id == high
        with pytest.raises(RuntimeError, match="outcome unknown"):
            await b.claim(token, lease_ms=30000)
        assert (await a.inspect(low)).state == "pending"
        assert await a.release(delivery)
        next_delivery = await b.claim(uuid4(), lease_ms=30000)
        assert next_delivery.task_id == high
        assert next_delivery.generation == 2
        assert await b.ack(next_delivery)
        assert (await a.claim(uuid4(), lease_ms=30000)).task_id == low


async def test_invalid_payloads_and_foreign_identity_fail_closed():
    async with queue_fixture() as (admin, first, second, args):
        a = PostgresLeaseQueue(first, **args)
        task_id = uuid4()
        with pytest.raises(ValueError, match="payload"):
            await a.enqueue(task_id, {"bad": float("nan")})
        assert await a.inspect(task_id) is None
        await a.enqueue(task_id, {"private": "value"})
        wrong = PostgresLeaseQueue(second, **{**args, "queue_id": uuid4()})
        with pytest.raises(RuntimeError, match="outcome unknown"):
            await wrong.claim(uuid4(), lease_ms=1000)
        await admin.execute(
            f'UPDATE "{args["tasks_table"]}" SET payload=$1 WHERE task_id=$2',
            "private bad json",
            task_id,
        )
        with pytest.raises(RuntimeError, match="outcome unknown") as exc:
            await a.claim(uuid4(), lease_ms=1000)
        assert "private" not in str(exc.value)
        assert (
            await admin.fetchval(
                f'SELECT state FROM "{args["tasks_table"]}" WHERE task_id=$1', task_id
            )
            == "pending"
        )


@pytest.mark.parametrize("table_key", ["tasks_table", "metadata_table"])
async def test_ambient_transaction_and_row_level_security_refused(table_key):
    async with queue_fixture() as (admin, first, _, args):
        queue = PostgresLeaseQueue(first, **args)
        async with first.transaction():
            with pytest.raises(RuntimeError, match="dedicated idle"):
                await queue.enqueue(uuid4(), {})
        await admin.execute(
            f'ALTER TABLE "{args[table_key]}" ENABLE ROW LEVEL SECURITY'
        )
        with pytest.raises(RuntimeError, match="outcome unknown"):
            await queue.enqueue(uuid4(), {})
        assert (
            await admin.fetchval(f'SELECT count(*) FROM "{args["tasks_table"]}"') == 0
        )


async def test_lost_claim_commit_is_inspectable_and_not_replayed():
    async with queue_fixture() as (_, first, second, args):

        class LostCommit:
            def __init__(self, connection):
                self.connection = connection

            def __getattr__(self, name):
                return getattr(self.connection, name)

            @asynccontextmanager
            async def transaction(self, **kwargs):
                async with self.connection.transaction(**kwargs):
                    yield
                raise OSError("private lost acknowledgement")

        writer = PostgresLeaseQueue(first, **args)
        task_id, claim_id = uuid4(), uuid4()
        await writer.enqueue(task_id, {"message": "private"})
        with pytest.raises(RuntimeError, match="outcome unknown") as exc:
            await PostgresLeaseQueue(LostCommit(first), **args).claim(
                claim_id, lease_ms=30000
            )
        assert "private" not in str(exc.value)
        observer = PostgresLeaseQueue(second, **args)
        found = await observer.inspect_claim(claim_id)
        assert found is not None
        assert found.task_id == task_id
        assert found.state == "leased"
        assert await observer.claim(uuid4(), lease_ms=30000) is None


async def test_cancel_after_committed_claim_is_reconciled_with_new_connection():
    async with queue_fixture() as (_, first, second, args):
        entered = asyncio.Event()

        class CancelAfterCommit:
            def __init__(self, connection):
                self.connection = connection

            def __getattr__(self, name):
                return getattr(self.connection, name)

            @asynccontextmanager
            async def transaction(self, **kwargs):
                async with self.connection.transaction(**kwargs):
                    yield
                entered.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    pass

        queue = PostgresLeaseQueue(first, **args)
        task_id, claim_id = uuid4(), uuid4()
        await queue.enqueue(task_id, {"value": 1})
        cancelling = PostgresLeaseQueue(CancelAfterCommit(first), **args)
        task = asyncio.create_task(cancelling.claim(claim_id, lease_ms=30000))
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert first.is_closed()
        found = await PostgresLeaseQueue(second, **args).inspect_claim(claim_id)
        assert found is not None
        assert found.task_id == task_id
        with pytest.raises(RuntimeError, match="replaced"):
            await cancelling.inspect(task_id)


async def test_replaced_table_and_replica_session_rejected():
    async with queue_fixture() as (admin, first, _, args):
        queue = PostgresLeaseQueue(first, **args)
        task_id = uuid4()
        await queue.enqueue(task_id, {})
        await first.execute("SET session_replication_role = replica")
        with pytest.raises(RuntimeError, match="outcome unknown"):
            await queue.claim(uuid4(), lease_ms=1000)
        await first.execute("SET session_replication_role = origin")
        await admin.execute(f'DROP TABLE "{args["tasks_table"]}"')
        await admin.execute(f'CREATE TABLE "{args["tasks_table"]}" (task_id UUID)')
        with pytest.raises(RuntimeError, match="outcome unknown"):
            await queue.inspect(task_id)


async def test_many_independent_claimers_never_share_a_live_receipt():
    async with queue_fixture() as (admin, first, _, args):
        queue = PostgresLeaseQueue(first, **args)
        tasks = [uuid4() for _ in range(15)]
        for task in tasks:
            assert await queue.enqueue(task, {"id": str(task)})
        connections = [
            await asyncpg.connect(os.environ["QUADKIT_TEST_POSTGRES_URL"])
            for _ in range(25)
        ]
        try:
            claimers = [
                PostgresLeaseQueue(connection, **args) for connection in connections
            ]
            results = await asyncio.gather(
                *(q.claim(uuid4(), lease_ms=30000) for q in claimers)
            )
            deliveries = [item for item in results if item is not None]
            assert len(deliveries) == 15
            assert {item.task_id for item in deliveries} == set(tasks)
            assert len({item.claim_id for item in deliveries}) == 15
            assert all(item.generation == 1 for item in deliveries)
            assert (
                await admin.fetchval(
                    f'SELECT count(*) FROM "{args["tasks_table"]}" WHERE state=$1',
                    "leased",
                )
                == 15
            )
        finally:
            await asyncio.gather(*(connection.close() for connection in connections))


async def test_lost_enqueue_and_ack_commit_reconcile_without_reusing_id():
    async with queue_fixture() as (_, first, second, args):

        class LostCommit:
            def __init__(self, connection):
                self.connection = connection

            def __getattr__(self, name):
                return getattr(self.connection, name)

            @asynccontextmanager
            async def transaction(self, **kwargs):
                async with self.connection.transaction(**kwargs):
                    yield
                raise OSError("lost response")

        unknown = PostgresLeaseQueue(LostCommit(first), **args)
        observer = PostgresLeaseQueue(second, **args)
        task_id = uuid4()
        with pytest.raises(RuntimeError, match="outcome unknown"):
            await unknown.enqueue(task_id, {"x": 1})
        assert (await observer.inspect(task_id)).state == "pending"
        assert not await observer.enqueue(task_id, {"x": 2})
        receipt = await observer.claim(uuid4(), lease_ms=30000)
        assert receipt is not None
        with pytest.raises(RuntimeError, match="outcome unknown"):
            await unknown.ack(receipt)
        assert (await observer.inspect(task_id)).state == "completed"
        assert not await observer.ack(receipt)
        assert not await observer.enqueue(task_id, {"x": 3})


async def test_cancellation_during_claim_rolls_back_before_commit():
    async with queue_fixture() as (_, first, second, args):
        entered = asyncio.Event()

        class PauseClaim:
            def __init__(self, connection):
                self.connection = connection

            def __getattr__(self, name):
                return getattr(self.connection, name)

            async def fetchrow(self, sql, *params):
                row = await self.connection.fetchrow(sql, *params)
                if sql.startswith("UPDATE") and "SET state='leased'" in sql:
                    entered.set()
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        return row
                return row

        creator = PostgresLeaseQueue(first, **args)
        task_id = uuid4()
        await creator.enqueue(task_id, {"x": 1})
        cancelling = PostgresLeaseQueue(PauseClaim(first), **args)
        work = asyncio.create_task(cancelling.claim(uuid4(), lease_ms=30000))
        await asyncio.wait_for(entered.wait(), 5)
        work.cancel()
        with pytest.raises(asyncio.CancelledError):
            await work
        assert first.is_closed()
        assert (
            await PostgresLeaseQueue(second, **args).inspect(task_id)
        ).state == "pending"


async def test_installer_is_fresh_and_rejects_existing_tables():
    async with queue_fixture() as (admin, first, _, args):
        queue = PostgresLeaseQueue(first, **args)
        task_id = uuid4()
        await queue.enqueue(task_id, {"x": 1})
        with pytest.raises(RuntimeError, match="outcome unknown"):
            await install_postgres_lease_queue(admin, **args)
        assert (await queue.inspect(task_id)).state == "pending"


async def test_stale_handler_can_duplicate_effects_after_lease_expiry():
    async with queue_fixture() as (_, first, second, args):
        a, b = PostgresLeaseQueue(first, **args), PostgresLeaseQueue(second, **args)
        task_id = uuid4()
        await a.enqueue(task_id, {"work": "ship"})
        old = await a.claim(uuid4(), lease_ms=300)
        effects = ["old-worker-effect"]
        await asyncio.sleep(0.4)
        new = await b.claim(uuid4(), lease_ms=30000)
        assert new is not None
        effects.append("new-worker-effect")
        assert not await a.ack(old)
        assert await b.ack(new)
        assert effects == ["old-worker-effect", "new-worker-effect"]


async def test_competing_ack_and_release_have_one_winner():
    async with queue_fixture() as (_, first, second, args):
        a, b = PostgresLeaseQueue(first, **args), PostgresLeaseQueue(second, **args)
        task_id = uuid4()
        await a.enqueue(task_id, {})
        delivery = await a.claim(uuid4(), lease_ms=30000)
        results = await asyncio.gather(a.ack(delivery), b.release(delivery))
        assert sorted(results) == [False, True]
        state = (await a.inspect(task_id)).state
        assert state == ("completed" if results[0] else "pending")


async def test_ddl_waits_for_active_queue_transaction_then_is_rejected():
    async with queue_fixture() as (admin, first, second, args):
        entered, release = asyncio.Event(), asyncio.Event()

        class PauseInsert:
            def __init__(self, connection):
                self.connection = connection

            def __getattr__(self, name):
                return getattr(self.connection, name)

            async def fetchrow(self, sql, *params):
                row = await self.connection.fetchrow(sql, *params)
                if sql.startswith("INSERT") and "ON CONFLICT" in sql:
                    entered.set()
                    await release.wait()
                return row

        queue = PostgresLeaseQueue(PauseInsert(first), **args)
        operation = asyncio.create_task(queue.enqueue(uuid4(), {}))
        await asyncio.wait_for(entered.wait(), 5)
        ddl = asyncio.create_task(
            second.execute(
                f'ALTER TABLE "{args["tasks_table"]}" ENABLE ROW LEVEL SECURITY'
            )
        )
        try:

            async def blocked():
                while not await admin.fetchval(
                    "SELECT cardinality(pg_blocking_pids($1)) > 0",
                    second.get_server_pid(),
                ):
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(blocked(), 5)
            assert not ddl.done()
        finally:
            release.set()
        assert await asyncio.wait_for(operation, 5)
        await asyncio.wait_for(ddl, 5)
        with pytest.raises(RuntimeError, match="outcome unknown"):
            await queue.claim(uuid4(), lease_ms=30000)


async def test_forged_and_mismatched_receipts_cannot_settle_live_task():
    from dataclasses import replace
    from datetime import timedelta

    async with queue_fixture() as (_, first, second, args):
        queue, observer = (
            PostgresLeaseQueue(first, **args),
            PostgresLeaseQueue(second, **args),
        )
        task_id = uuid4()
        await queue.enqueue(task_id, {})
        delivery = await queue.claim(uuid4(), lease_ms=30000)
        assert delivery is not None
        with pytest.raises(ValueError, match="belong"):
            await queue.ack(replace(delivery, queue_id=uuid4()))
        assert not await queue.ack(replace(delivery, claim_id=uuid4()))
        assert not await queue.release(
            replace(delivery, generation=delivery.generation + 1)
        )
        assert not await queue.ack(
            replace(delivery, deadline=delivery.deadline + timedelta(microseconds=1))
        )
        assert (await observer.inspect(task_id)).state == "leased"
        assert await observer.ack(delivery)


async def test_exhausted_generation_fails_without_changing_the_task():
    async with queue_fixture() as (admin, first, _, args):
        queue = PostgresLeaseQueue(first, **args)
        task_id = uuid4()
        await queue.enqueue(task_id, {})
        await admin.execute(
            f'UPDATE "{args["tasks_table"]}" SET generation=$1 WHERE task_id=$2',
            2**63 - 1,
            task_id,
        )
        with pytest.raises(RuntimeError, match="outcome unknown"):
            await queue.claim(uuid4(), lease_ms=1000)
        item = await queue.inspect(task_id)
        assert item.state == "pending"
        assert item.generation == 2**63 - 1


async def test_lost_install_commit_requires_independent_inspection():
    async with queue_fixture() as (admin, first, _, _):

        class LostCommit:
            def __init__(self, connection):
                self.connection = connection

            def __getattr__(self, name):
                return getattr(self.connection, name)

            @asynccontextmanager
            async def transaction(self, **kwargs):
                async with self.connection.transaction(**kwargs):
                    yield
                raise OSError("secret installation failure")

        suffix = uuid4().hex
        extra = {
            "tasks_table": f"extra_tasks_{suffix}",
            "metadata_table": f"extra_meta_{suffix}",
            "queue_id": uuid4(),
        }
        try:
            with pytest.raises(RuntimeError, match="outcome unknown") as exc:
                await install_postgres_lease_queue(LostCommit(admin), **extra)
            assert "secret" not in str(exc.value)
            observer = PostgresLeaseQueue(first, **extra)
            task_id = uuid4()
            assert await observer.enqueue(task_id, {})
            with pytest.raises(RuntimeError, match="outcome unknown"):
                await install_postgres_lease_queue(admin, **extra)
        finally:
            await admin.execute(f'DROP TABLE IF EXISTS "{extra["tasks_table"]}"')
            await admin.execute(f'DROP TABLE IF EXISTS "{extra["metadata_table"]}"')


async def test_inventory_pages_all_states_without_payload_or_claim():
    from quadkit.tasks import PostgresLeaseReference

    async with queue_fixture() as (_, first, second, args):
        queue, observer = (
            PostgresLeaseQueue(first, **args),
            PostgresLeaseQueue(second, **args),
        )
        ids = [uuid4() for _ in range(4)]
        for index, task_id in enumerate(ids):
            await queue.enqueue(task_id, {"private": "payload"}, priority=40 - index)
        complete = await queue.claim(uuid4(), lease_ms=30000)
        assert await queue.ack(complete)
        expired = await queue.claim(uuid4(), lease_ms=200)
        await asyncio.sleep(0.3)
        # Reclaim selects the expired highest-priority item; create a live claim
        # first by using the expired receipt only after making another row higher.
        live = await observer.claim(uuid4(), lease_ms=30000)
        assert live.task_id == expired.task_id
        # A second short claim creates an expired row while the first remains live.
        expired = await queue.claim(uuid4(), lease_ms=200)
        await asyncio.sleep(0.3)
        refs = []
        cursor = None
        while True:
            page = await observer.list_tasks(after=cursor, limit=2)
            if not page:
                break
            refs.extend(page)
            cursor = page[-1].task_id
        assert [x.task_id for x in refs] == sorted(ids)
        assert all(type(x) is PostgresLeaseReference for x in refs)
        states = {x.task_id: x.state for x in refs}
        assert states == {
            complete.task_id: "completed",
            live.task_id: "leased",
            expired.task_id: "expired",
            ids[3]: "pending",
        }
        assert not hasattr(refs[0], "payload")
        assert not hasattr(refs[0], "claim_id")
        assert "private" not in repr(refs)
        assert (await observer.inspect(live.task_id)).claim_id == live.claim_id


async def test_inventory_late_commit_below_cursor_requires_rescan():
    async with queue_fixture() as (_, first, second, args):
        queue = PostgresLeaseQueue(first, **args)
        low, high = sorted([uuid4(), uuid4()])
        transaction = second.transaction()
        await transaction.start()
        try:
            # Simulate an enqueue whose transaction has not yet committed.
            await second.execute(
                f"INSERT INTO \"{args['tasks_table']}\" (task_id,payload,priority,state,generation) VALUES ($1,$2,0,'pending',0)",
                low,
                "{}",
            )
            assert await queue.enqueue(high, {})
            first_page = await queue.list_tasks(limit=1)
            assert [x.task_id for x in first_page] == [high]
            await transaction.commit()
            assert await queue.list_tasks(after=high, limit=1) == ()
            assert [x.task_id for x in await queue.list_tasks()] == [low, high]
        finally:
            if second.is_in_transaction():
                await transaction.rollback()


async def test_inventory_validates_inputs_rows_and_identity():
    async with queue_fixture() as (admin, first, second, args):
        queue = PostgresLeaseQueue(first, **args)
        for limit in (0, 1001, True, 1.0):
            with pytest.raises(ValueError, match="limit"):
                await queue.list_tasks(limit=limit)
        with pytest.raises(ValueError, match="after"):
            await queue.list_tasks(after="private")
        task_id = uuid4()
        await queue.enqueue(task_id, {"private": "x"})

        class CorruptPage:
            def __getattr__(self, name):
                return getattr(second, name)

            async def fetch(self, sql, *params):
                rows = await second.fetch(sql, *params)
                if "statement_timestamp() AS now" in sql:
                    row = dict(rows[0])
                    row["state"] = "private bad state"
                    return [row]
                return rows

        with pytest.raises(RuntimeError, match="outcome unknown") as exc:
            await PostgresLeaseQueue(CorruptPage(), **args).list_tasks()
        assert "private" not in str(exc.value)
        wrong = PostgresLeaseQueue(second, **{**args, "queue_id": uuid4()})
        with pytest.raises(RuntimeError, match="outcome unknown"):
            await wrong.list_tasks()
        await admin.execute(
            f'ALTER TABLE "{args["tasks_table"]}" ENABLE ROW LEVEL SECURITY'
        )
        with pytest.raises(RuntimeError, match="outcome unknown"):
            await queue.list_tasks()


async def test_inventory_cancellation_terminates_connection():
    async with queue_fixture() as (_, first, second, args):
        creator = PostgresLeaseQueue(first, **args)
        task_id = uuid4()
        await creator.enqueue(task_id, {})
        entered = asyncio.Event()

        class SwallowCancellation:
            def __getattr__(self, name):
                return getattr(second, name)

            async def fetch(self, sql, *params):
                rows = await second.fetch(sql, *params)
                if "statement_timestamp() AS now" in sql:
                    entered.set()
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        return rows
                return rows

        reader = PostgresLeaseQueue(SwallowCancellation(), **args)
        running = asyncio.create_task(reader.list_tasks())
        await asyncio.wait_for(entered.wait(), 5)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        assert second.is_closed()
        assert (await creator.inspect(task_id)).state == "pending"
        with pytest.raises(RuntimeError, match="must be replaced"):
            await reader.list_tasks()


async def test_inventory_detects_duplicate_or_out_of_order_rows():
    async with queue_fixture() as (_, first, second, args):
        queue = PostgresLeaseQueue(first, **args)
        for _ in range(2):
            await queue.enqueue(uuid4(), {})

        class ReversePage:
            def __getattr__(self, name):
                return getattr(second, name)

            async def fetch(self, sql, *params):
                rows = await second.fetch(sql, *params)
                return (
                    list(reversed(rows))
                    if "statement_timestamp() AS now" in sql
                    else rows
                )

        with pytest.raises(RuntimeError, match="outcome unknown"):
            await PostgresLeaseQueue(ReversePage(), **args).list_tasks()


@pytest.mark.parametrize("operation", ["ack", "release", "renew"])
async def test_expiry_while_waiting_for_row_lock_refuses_settlement(operation):
    async with queue_fixture() as (admin, first, second, args):
        queue = PostgresLeaseQueue(first, **args)
        other = PostgresLeaseQueue(second, **args)
        task_id = uuid4()
        await queue.enqueue(task_id, {})
        delivery = await queue.claim(uuid4(), lease_ms=1200)
        assert delivery is not None
        transaction = admin.transaction()
        await transaction.start()
        pending = None
        try:
            await admin.fetchrow(
                f'SELECT task_id FROM "{args["tasks_table"]}" WHERE task_id=$1 FOR UPDATE',
                task_id,
            )
            call = getattr(queue, operation)
            pending = asyncio.create_task(
                call(delivery, lease_ms=10000)
                if operation == "renew"
                else call(delivery)
            )

            async def wait_for_lock():
                while not await admin.fetchval(
                    "SELECT cardinality(pg_blocking_pids($1)) > 0",
                    first.get_server_pid(),
                ):
                    if pending.done():
                        raise AssertionError("operation finished before row lock wait")
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(wait_for_lock(), 5)
            assert await admin.fetchval(
                "SELECT clock_timestamp() < $1::timestamptz", delivery.deadline
            ), "lease expired before the operation began waiting"
            await admin.execute(
                "SELECT pg_sleep(GREATEST(0, extract(epoch from ($1::timestamptz - clock_timestamp())) + 0.05))",
                delivery.deadline,
            )
        except BaseException:
            if pending is not None:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
            raise
        finally:
            await transaction.rollback()
        result = await asyncio.wait_for(pending, 5)
        assert result is (None if operation == "renew" else False)
        assert (await other.inspect(task_id)).state == "expired"
        replacement = await other.claim(uuid4(), lease_ms=10000)
        assert replacement is not None
        assert replacement.generation == delivery.generation + 1
        assert await other.ack(replacement)


@pytest.mark.parametrize("operation", ["ack", "release", "renew"])
@pytest.mark.parametrize("replace_claim", [False, True])
async def test_lock_wait_rechecks_current_receipt(operation, replace_claim):
    async with queue_fixture() as (admin, first, second, args):
        queue = PostgresLeaseQueue(first, **args)
        other = PostgresLeaseQueue(second, **args)
        task_id = uuid4()
        await queue.enqueue(task_id, {"item": 1})
        delivery = await queue.claim(uuid4(), lease_ms=15000)
        transaction = admin.transaction()
        await transaction.start()
        pending = None
        try:
            await admin.fetchrow(
                f'SELECT task_id FROM "{args["tasks_table"]}" WHERE task_id=$1 FOR UPDATE',
                task_id,
            )
            call = getattr(queue, operation)
            pending = asyncio.create_task(
                call(delivery, lease_ms=15000)
                if operation == "renew"
                else call(delivery)
            )

            async def wait_for_lock():
                while not await admin.fetchval(
                    "SELECT cardinality(pg_blocking_pids($1)) > 0",
                    first.get_server_pid(),
                ):
                    if pending.done():
                        raise AssertionError("operation did not wait for row lock")
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(wait_for_lock(), 5)
            replacement_id = uuid4()
            if replace_claim:
                await admin.execute(
                    f'UPDATE "{args["tasks_table"]}" SET claim_id=$2, generation=generation+1 WHERE task_id=$1',
                    task_id,
                    replacement_id,
                )
            await transaction.commit()
        except BaseException:
            await transaction.rollback()
            if pending is not None:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
            raise
        result = await asyncio.wait_for(pending, 5)
        current = await other.inspect(task_id)
        if replace_claim:
            assert result is (None if operation == "renew" else False)
            assert current.claim_id == replacement_id
            assert current.generation == delivery.generation + 1
        elif operation == "ack":
            assert result is True
            assert current.state == "completed"
        elif operation == "release":
            assert result is True
            assert current.state == "pending"
        else:
            assert result is not None
            assert result.deadline > delivery.deadline
            assert current.deadline == result.deadline
            assert not await other.ack(delivery)
            assert await other.ack(result)


async def test_cancellation_while_waiting_for_settlement_lock_invalidates_connection():
    async with queue_fixture() as (admin, first, second, args):
        queue = PostgresLeaseQueue(first, **args)
        other = PostgresLeaseQueue(second, **args)
        task_id = uuid4()
        await queue.enqueue(task_id, {})
        delivery = await queue.claim(uuid4(), lease_ms=10000)
        async with admin.transaction():
            await admin.fetchrow(
                f'SELECT task_id FROM "{args["tasks_table"]}" WHERE task_id=$1 FOR UPDATE',
                task_id,
            )
            pending = asyncio.create_task(queue.ack(delivery))

            async def wait_for_lock():
                while not await admin.fetchval(
                    "SELECT cardinality(pg_blocking_pids($1)) > 0",
                    first.get_server_pid(),
                ):
                    if pending.done():
                        raise AssertionError("operation did not wait for row lock")
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(wait_for_lock(), 5)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(pending, 5)
        assert first.is_closed()
        assert (await other.inspect(task_id)).state == "leased"
        assert await other.ack(delivery)
