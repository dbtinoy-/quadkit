"""Experimental counter-trigger schema, not a production migration or capability.

These tests exercise assumptions in POSTGRES_EVENT_CURSOR_DESIGN.md with real
PostgreSQL transactions and the production event/outbox write paths. The
ordinary PostgreSQL store remains marked unsafe for cursor-based consumers.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import os
from uuid import uuid4

import asyncpg
import pytest

from quadkit.contracts.domain import DomainEvent
from quadkit.events.exceptions import EventStoreError
from quadkit.events.stores import (
    OutboxEventStore,
    PostgresEventStore,
    PostgresEventStoreConfig,
)
from quadkit.sql.providers.postgres_provider import PostgresProvider

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.environ.get("QUADKIT_TEST_POSTGRES_URL"),
        reason="QUADKIT_TEST_POSTGRES_URL is required",
    ),
]


@asynccontextmanager
async def experimental_schema():
    suffix = uuid4().hex
    events, counters, function, outbox = (
        f"evt_{suffix}",
        f"counter_{suffix}",
        f"alloc_{suffix}",
        f"out_{suffix}",
    )
    admin = await asyncpg.connect(os.environ["QUADKIT_TEST_POSTGRES_URL"])
    first = PostgresProvider(os.environ["QUADKIT_TEST_POSTGRES_URL"])
    second = PostgresProvider(os.environ["QUADKIT_TEST_POSTGRES_URL"])
    try:
        await first.connect()
        await second.connect()
        await admin.execute(
            f'CREATE TABLE "{counters}" (id INTEGER PRIMARY KEY, value BIGINT NOT NULL)'
        )
        await admin.execute(f'INSERT INTO "{counters}" VALUES (1, 0)')
        await admin.execute(
            f'CREATE TABLE "{events}" (global_sequence BIGINT PRIMARY KEY, '
            "stream_id TEXT NOT NULL, stream_version INTEGER NOT NULL, "
            "event_id TEXT NOT NULL, event_type TEXT NOT NULL, "
            "event_data BYTEA NOT NULL, metadata BYTEA NOT NULL, timestamp TIMESTAMPTZ, "
            "UNIQUE (stream_id, stream_version))"
        )
        await admin.execute(
            f'CREATE TABLE "{outbox}" (event_id TEXT PRIMARY KEY, event_type TEXT NOT NULL, '
            "event_data TEXT NOT NULL, metadata TEXT NOT NULL, timestamp TEXT NOT NULL, status TEXT NOT NULL)"
        )
        await admin.execute(
            f'CREATE FUNCTION "{function}"() RETURNS trigger LANGUAGE plpgsql AS $$ '
            f'BEGIN UPDATE "{counters}" SET value = value + 1 WHERE id = 1 RETURNING value INTO NEW.global_sequence; '
            "RETURN NEW; END $$"
        )
        await admin.execute(
            f'CREATE TRIGGER allocate_position BEFORE INSERT ON "{events}" '
            f'FOR EACH ROW EXECUTE FUNCTION "{function}"()'
        )
        store_a = PostgresEventStore(
            PostgresEventStoreConfig(events_table=events), first
        )
        store_b = PostgresEventStore(
            PostgresEventStoreConfig(events_table=events), second
        )
        yield admin, first, second, store_a, store_b, events, counters, outbox
    finally:
        await second.disconnect()
        await first.disconnect()
        await admin.execute(f'DROP TABLE IF EXISTS "{outbox}"')
        await admin.execute(f'DROP TABLE IF EXISTS "{events}"')
        await admin.execute(f'DROP FUNCTION IF EXISTS "{function}"()')
        await admin.execute(f'DROP TABLE IF EXISTS "{counters}"')
        await admin.close()


async def wait_until_blocked(admin, blocked_pid: int, blocker_pid: int) -> None:
    async def poll():
        while not await admin.fetchval(
            "SELECT $1::int = ANY(pg_blocking_pids($2::int))", blocker_pid, blocked_pid
        ):
            await asyncio.sleep(0.01)

    await asyncio.wait_for(poll(), 10)


class AbortOuterError(Exception):
    pass


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["commit", "rollback"])
async def test_counter_serializes_outer_transaction_with_outbox_writer(outcome):
    async with experimental_schema() as (
        admin,
        first,
        second,
        a,
        b,
        events,
        counters,
        outbox,
    ):
        pid_future = asyncio.get_running_loop().create_future()

        async def write_later():
            async with second.transaction():
                result = await second.execute_query("SELECT pg_backend_pid() AS pid")
                pid_future.set_result(result.rows[0]["pid"])
                return await OutboxEventStore(b, outbox).append(
                    "second", [DomainEvent()]
                )

        task = None
        try:
            try:
                async with first.transaction():
                    pid_a = (
                        await first.execute_query("SELECT pg_backend_pid() AS pid")
                    ).rows[0]["pid"]
                    assert await a.append("first", [DomainEvent(), DomainEvent()]) == 2
                    task = asyncio.create_task(write_later())
                    pid_b = await asyncio.wait_for(pid_future, 5)
                    await wait_until_blocked(admin, pid_b, pid_a)
                    assert await admin.fetchval(f'SELECT COUNT(*) FROM "{events}"') == 0
                    assert await admin.fetchval(f'SELECT value FROM "{counters}"') == 0
                    if outcome == "rollback":
                        raise AbortOuterError
            except AbortOuterError:
                assert outcome == "rollback"
            assert await asyncio.wait_for(task, 10) == 1
            rows = await admin.fetch(
                f'SELECT global_sequence, stream_id FROM "{events}" ORDER BY global_sequence'
            )
            assert [(r["global_sequence"], r["stream_id"]) for r in rows] == (
                [(1, "first"), (2, "first"), (3, "second")]
                if outcome == "commit"
                else [(1, "second")]
            )
            assert await admin.fetchval(f'SELECT COUNT(*) FROM "{outbox}"') == 1
            assert await admin.fetchval(f'SELECT value FROM "{counters}"') == len(rows)
            assert b.sequence_cursor_commit_ordered is False
        finally:
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_savepoint_rollback_releases_counter_and_later_write_allocates_after_commit():
    async with experimental_schema() as (
        admin,
        first,
        second,
        a,
        b,
        events,
        counters,
        _,
    ):
        async with first.transaction():
            try:
                async with first.transaction():
                    await a.append("rolled_back", [DomainEvent()])
                    raise AbortOuterError
            except AbortOuterError:
                pass
            # The rolled-back savepoint relinquished its counter lock and increment.
            assert await asyncio.wait_for(b.append("other", [DomainEvent()]), 10) == 1
            assert await a.append("later", [DomainEvent()]) == 1
        rows = await admin.fetch(
            f'SELECT global_sequence, stream_id FROM "{events}" ORDER BY global_sequence'
        )
        assert [(r["global_sequence"], r["stream_id"]) for r in rows] == [
            (1, "other"),
            (2, "later"),
        ]
        assert await admin.fetchval(f'SELECT value FROM "{counters}"') == 2


@pytest.mark.asyncio
async def test_naive_counter_trigger_can_deadlock_with_existing_stream_locks():
    async with experimental_schema() as (admin, first, second, a, b, events, _, __):
        pid_future = asyncio.get_running_loop().create_future()

        async def writer_b():
            async with second.transaction():
                result = await second.execute_query("SELECT pg_backend_pid() AS pid")
                pid_future.set_result(result.rows[0]["pid"])
                return await b.append("second", [DomainEvent()])

        task = None
        a_error = None
        try:
            try:
                async with first.transaction():
                    pid_a = (
                        await first.execute_query("SELECT pg_backend_pid() AS pid")
                    ).rows[0]["pid"]
                    await a.append("first", [DomainEvent()])
                    task = asyncio.create_task(writer_b())
                    pid_b = await asyncio.wait_for(pid_future, 5)
                    # B holds the second stream advisory lock but waits for A's counter.
                    await wait_until_blocked(admin, pid_b, pid_a)
                    # A now waits for B's stream lock, forming a cycle.
                    async with asyncio.timeout(15):
                        await a.append("second", [DomainEvent()])
            except Exception as exc:  # noqa: BLE001 — examine which writer PostgreSQL aborted
                a_error = exc
            result_b = (await asyncio.gather(task, return_exceptions=True))[0]
            errors = [
                item for item in (a_error, result_b) if isinstance(item, BaseException)
            ]
            assert len(errors) == 1
            chain = []
            error = errors[0]
            while error is not None:
                chain.append(str(error).lower())
                error = error.__cause__
            assert any("deadlock detected" in message for message in chain)
            rows = await admin.fetch(
                f'SELECT global_sequence FROM "{events}" ORDER BY global_sequence'
            )
            assert [row["global_sequence"] for row in rows] in ([1], [1, 2])
        finally:
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_insert_trigger_alone_does_not_protect_against_position_updates():
    async with experimental_schema() as (admin, _, __, a, ___, events, ____, _____):
        await a.append("first", [DomainEvent(), DomainEvent()])
        assert [event.sequence_number async for event in a.stream_all()] == [1, 2]
        await a.append("later", [DomainEvent()])
        # A role allowed to update positions can move the later row behind a checkpoint.
        await admin.execute(
            f'UPDATE "{events}" SET global_sequence = 0 WHERE global_sequence = 3'
        )
        assert [
            event.sequence_number async for event in a.stream_all(from_position=2)
        ] == []
        assert await admin.fetchval(f'SELECT COUNT(*) FROM "{events}"') == 3


@pytest.mark.asyncio
async def test_outbox_insert_failure_rolls_back_event_and_counter_allocations():
    async with experimental_schema() as (admin, _, __, a, b, events, counters, outbox):
        function = f"reject_{uuid4().hex}"
        try:
            await admin.execute(
                f'CREATE FUNCTION "{function}"() RETURNS trigger LANGUAGE plpgsql '
                "AS $$ BEGIN RETURN NULL; END $$"
            )
            await admin.execute(
                f'CREATE TRIGGER reject_insert BEFORE INSERT ON "{outbox}" '
                f'FOR EACH ROW EXECUTE FUNCTION "{function}"()'
            )
            with pytest.raises(EventStoreError, match="Could not write outbox event"):
                await OutboxEventStore(a, outbox).append(
                    "failed", [DomainEvent(), DomainEvent()]
                )
            assert await admin.fetchval(f'SELECT COUNT(*) FROM "{events}"') == 0
            assert await admin.fetchval(f'SELECT value FROM "{counters}"') == 0
            assert await b.append("after", [DomainEvent()]) == 1
            assert await admin.fetchval(f'SELECT global_sequence FROM "{events}"') == 1
        finally:
            await admin.execute(f'DROP TRIGGER IF EXISTS reject_insert ON "{outbox}"')
            await admin.execute(f'DROP FUNCTION IF EXISTS "{function}"()')


@pytest.mark.asyncio
async def test_cancelled_waiting_writer_does_not_consume_a_counter_position():
    async with experimental_schema() as (
        admin,
        first,
        second,
        a,
        b,
        events,
        counters,
        _,
    ):
        pid_future = asyncio.get_running_loop().create_future()

        async def blocked_write():
            async with second.transaction():
                pid = (
                    await second.execute_query("SELECT pg_backend_pid() AS pid")
                ).rows[0]["pid"]
                pid_future.set_result(pid)
                await b.append("cancelled", [DomainEvent()])

        task = None
        try:
            async with first.transaction():
                pid_a = (
                    await first.execute_query("SELECT pg_backend_pid() AS pid")
                ).rows[0]["pid"]
                await a.append("first", [DomainEvent()])
                task = asyncio.create_task(blocked_write())
                pid_b = await asyncio.wait_for(pid_future, 5)
                await wait_until_blocked(admin, pid_b, pid_a)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            assert await b.append("after", [DomainEvent()]) == 1
            rows = await admin.fetch(
                f'SELECT global_sequence, stream_id FROM "{events}" ORDER BY global_sequence'
            )
            assert [(r["global_sequence"], r["stream_id"]) for r in rows] == [
                (1, "first"),
                (2, "after"),
            ]
            assert await admin.fetchval(f'SELECT value FROM "{counters}"') == 2
        finally:
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


async def lock_counter_first(provider, counters):
    """Test-only lock step; callers must own an outer provider transaction."""
    result = await provider.execute_query(
        f'SELECT value FROM "{counters}" WHERE id = 1 FOR UPDATE'
    )
    assert result.success is True
    assert result.row_count == 1
    assert len(result.rows) == 1


async def append_counter_first(provider, counters, store, stream):
    """Experimental convention, not a database-enforced writer contract."""
    async with provider.transaction():
        await lock_counter_first(provider, counters)
        return await store.append(stream, [DomainEvent()])


def assert_deadlock(error):
    chain = []
    while error is not None:
        chain.append(str(error).lower())
        error = error.__cause__
    assert any("deadlock detected" in message for message in chain)


@pytest.mark.asyncio
@pytest.mark.parametrize("writer_b_mode", ["counter_first", "legacy"])
async def test_counter_first_stream_order_depends_on_all_writers(writer_b_mode):
    async with experimental_schema() as (
        admin,
        first,
        second,
        a,
        b,
        events,
        counters,
        outbox,
    ):
        pid_future = asyncio.get_running_loop().create_future()

        async def writer_b():
            async with second.transaction():
                result = await second.execute_query("SELECT pg_backend_pid() AS pid")
                pid_future.set_result(result.rows[0]["pid"])
                outbox_store = OutboxEventStore(b, outbox)
                if writer_b_mode == "counter_first":
                    return await append_counter_first(
                        second, counters, outbox_store, "second"
                    )
                return await outbox_store.append("second", [DomainEvent()])

        task = None
        a_error = None
        try:
            try:
                async with first.transaction():
                    pid_a = (
                        await first.execute_query("SELECT pg_backend_pid() AS pid")
                    ).rows[0]["pid"]
                    await lock_counter_first(first, counters)
                    assert await a.append("first", [DomainEvent()]) == 1
                    task = asyncio.create_task(writer_b())
                    pid_b = await asyncio.wait_for(pid_future, 5)
                    await wait_until_blocked(admin, pid_b, pid_a)
                    # B either waits before taking stream B, or (legacy) holds it.
                    async with asyncio.timeout(15):
                        assert await a.append("second", [DomainEvent()]) == 1
            except Exception as exc:  # noqa: BLE001 — identify the aborted database writer
                a_error = exc
            result_b = (
                await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 10)
            )[0]
            errors = [
                item for item in (a_error, result_b) if isinstance(item, BaseException)
            ]
            rows = await admin.fetch(
                f'SELECT global_sequence, stream_id, stream_version FROM "{events}" ORDER BY global_sequence'
            )
            values = [
                (row["global_sequence"], row["stream_id"], row["stream_version"])
                for row in rows
            ]
            if writer_b_mode == "counter_first":
                assert not errors
                assert result_b == 2
                assert values == [(1, "first", 1), (2, "second", 1), (3, "second", 2)]
                assert await admin.fetchval(f'SELECT COUNT(*) FROM "{outbox}"') == 1
            else:
                assert len(errors) == 1
                assert_deadlock(errors[0])
                assert values in (
                    [(1, "second", 1)],
                    [(1, "first", 1), (2, "second", 1)],
                )
                assert await admin.fetchval(f'SELECT COUNT(*) FROM "{outbox}"') == (
                    1 if a_error else 0
                )
            assert await admin.fetchval(f'SELECT value FROM "{counters}"') == len(
                values
            )
        finally:
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_counter_first_can_still_deadlock_with_outer_business_lock():
    async with experimental_schema() as (
        admin,
        first,
        second,
        a,
        b,
        events,
        counters,
        _,
    ):
        business = f"biz_{uuid4().hex}"
        await admin.execute(
            f'CREATE TABLE "{business}" (id INTEGER PRIMARY KEY, value INTEGER NOT NULL)'
        )
        await admin.execute(f'INSERT INTO "{business}" VALUES (1, 0)')
        pid_future = asyncio.get_running_loop().create_future()

        async def writer_b():
            async with second.transaction():
                await second.execute(
                    f'UPDATE "{business}" SET value = value + 1 WHERE id = 1'
                )
                result = await second.execute_query("SELECT pg_backend_pid() AS pid")
                pid_future.set_result(result.rows[0]["pid"])
                return await append_counter_first(second, counters, b, "second")

        task = None
        a_error = None
        try:
            try:
                async with first.transaction():
                    pid_a = (
                        await first.execute_query("SELECT pg_backend_pid() AS pid")
                    ).rows[0]["pid"]
                    await append_counter_first(first, counters, a, "first")
                    task = asyncio.create_task(writer_b())
                    pid_b = await asyncio.wait_for(pid_future, 5)
                    await wait_until_blocked(admin, pid_b, pid_a)
                    # A holds the counter and needs B's business row; B needs A's counter.
                    async with asyncio.timeout(15):
                        await first.execute(
                            f'UPDATE "{business}" SET value = value + 1 WHERE id = 1'
                        )
            except Exception as exc:  # noqa: BLE001 — identify the aborted database writer
                a_error = exc
            result_b = (
                await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 10)
            )[0]
            errors = [
                item for item in (a_error, result_b) if isinstance(item, BaseException)
            ]
            assert len(errors) == 1
            assert_deadlock(errors[0])
            rows = await admin.fetch(
                f'SELECT global_sequence, stream_id FROM "{events}"'
            )
            assert [(row["global_sequence"], row["stream_id"]) for row in rows] in (
                [(1, "first")],
                [(1, "second")],
            )
            assert await admin.fetchval(f'SELECT value FROM "{business}"') == 1
            assert await admin.fetchval(f'SELECT value FROM "{counters}"') == 1
        finally:
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await admin.execute(f'DROP TABLE IF EXISTS "{business}"')


@pytest.mark.asyncio
async def test_counter_first_per_table_can_deadlock_across_two_event_tables():
    async with experimental_schema() as (
        admin,
        first,
        second,
        a_one,
        b_one,
        events_one,
        counters_one,
        _,
    ):
        async with experimental_schema() as (
            _,
            __,
            ___,
            ____,
            _____,
            events_two,
            counters_two,
            ______,
        ):
            a_two = PostgresEventStore(
                PostgresEventStoreConfig(events_table=events_two), first
            )
            b_two = PostgresEventStore(
                PostgresEventStoreConfig(events_table=events_two), second
            )
            pid_future = asyncio.get_running_loop().create_future()

            async def writer_b():
                async with second.transaction():
                    await append_counter_first(second, counters_two, b_two, "b")
                    pid = (
                        await second.execute_query("SELECT pg_backend_pid() AS pid")
                    ).rows[0]["pid"]
                    pid_future.set_result(pid)
                    return await append_counter_first(second, counters_one, b_one, "b")

            task = None
            a_error = None
            try:
                try:
                    async with first.transaction():
                        pid_a = (
                            await first.execute_query("SELECT pg_backend_pid() AS pid")
                        ).rows[0]["pid"]
                        await append_counter_first(first, counters_one, a_one, "a")
                        task = asyncio.create_task(writer_b())
                        pid_b = await asyncio.wait_for(pid_future, 5)
                        await wait_until_blocked(admin, pid_b, pid_a)
                        # Each outer transaction has already locked a different counter.
                        async with asyncio.timeout(15):
                            await append_counter_first(first, counters_two, a_two, "a")
                except Exception as exc:  # noqa: BLE001 — identify the aborted database writer
                    a_error = exc
                result_b = (
                    await asyncio.wait_for(
                        asyncio.gather(task, return_exceptions=True), 10
                    )
                )[0]
                errors = [
                    item
                    for item in (a_error, result_b)
                    if isinstance(item, BaseException)
                ]
                assert len(errors) == 1
                assert_deadlock(errors[0])
                for table, counter in (
                    (events_one, counters_one),
                    (events_two, counters_two),
                ):
                    rows = await admin.fetch(
                        f'SELECT global_sequence, stream_id FROM "{table}"'
                    )
                    assert [
                        (row["global_sequence"], row["stream_id"]) for row in rows
                    ] == [(1, "b" if a_error else "a")]
                    assert await admin.fetchval(f'SELECT value FROM "{counter}"') == 1
            finally:
                if task is not None and not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
