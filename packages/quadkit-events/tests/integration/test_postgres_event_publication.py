"""Post-commit publication primitive against real PostgreSQL.

The consumer guard remains enabled; this is not a finished delivery integration.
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
from quadkit.events.stores import PostgresEventStore, PostgresEventStoreConfig
from quadkit.events.stores.postgres.publication import PostgresEventPublication
from quadkit.sql.providers.postgres_provider import PostgresProvider

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("QUADKIT_TEST_POSTGRES_URL"),
        reason="live PostgreSQL required",
    ),
]


@asynccontextmanager
async def fixture():
    url = os.environ["QUADKIT_TEST_POSTGRES_URL"]
    suffix = uuid4().hex
    events, feed, counter = (f"evt_{suffix}", f"feed_{suffix}", f"counter_{suffix}")
    admin = await asyncpg.connect(url)
    a, b = PostgresProvider(url), PostgresProvider(url)
    first, second = await asyncpg.connect(url), await asyncpg.connect(url)
    try:
        await a.connect()
        await b.connect()
        await admin.execute(
            f'CREATE TABLE "{events}" (global_sequence BIGSERIAL PRIMARY KEY, '
            "stream_id TEXT NOT NULL, stream_version INTEGER NOT NULL, event_id TEXT NOT NULL, "
            "event_type TEXT NOT NULL, event_data BYTEA NOT NULL, metadata BYTEA NOT NULL, "
            "timestamp TIMESTAMPTZ, UNIQUE(stream_id, stream_version))"
        )
        await admin.execute(
            f'CREATE TABLE "{counter}" (id SMALLINT PRIMARY KEY CHECK (id = 1), '
            "position BIGINT NOT NULL CHECK (position >= 0))"
        )
        await admin.execute(f'INSERT INTO "{counter}" VALUES (1, 0)')
        await admin.execute(
            f'CREATE TABLE "{feed}" (position BIGINT PRIMARY KEY CHECK(position > 0), '
            f'source_sequence BIGINT NOT NULL UNIQUE REFERENCES "{events}"(global_sequence) ON DELETE RESTRICT)'
        )
        config = PostgresEventStoreConfig(events_table=events)
        args = {"events_table": events, "feed_table": feed, "counter_table": counter}
        yield (
            admin,
            a,
            b,
            PostgresEventStore(config, a),
            PostgresEventStore(config, b),
            first,
            second,
            args,
        )
    finally:
        await first.close()
        await second.close()
        await b.disconnect()
        await a.disconnect()
        await admin.execute(f'DROP TABLE IF EXISTS "{feed}"')
        await admin.execute(f'DROP TABLE IF EXISTS "{counter}"')
        await admin.execute(f'DROP TABLE IF EXISTS "{events}"')
        await admin.close()


async def test_late_source_commit_is_published_after_visible_event():
    async with fixture() as (_, slow_provider, _, slow, fast, first, _, args):
        publisher = PostgresEventPublication(first, **args)
        async with slow_provider.transaction():
            await slow.append("slow", [DomainEvent()])
            await fast.append("fast", [DomainEvent()])
            assert await publisher.publish_batch() == 1
            page = await publisher.read_batch()
            assert [
                (row["publication_position"], row["source_sequence"]) for row in page
            ] == [(1, 2)]
        assert await publisher.publish_batch() == 1
        late = await publisher.read_batch(1)
        assert [
            (row["publication_position"], row["source_sequence"]) for row in late
        ] == [(2, 1)]
        assert await publisher.publish_batch() == 0
        assert slow.sequence_cursor_commit_ordered is False


async def test_real_publishers_serialize_and_restart_without_duplicates():
    async with fixture() as (_, _, _, slow, _, first, second, args):
        await slow.append("stream", [DomainEvent(), DomainEvent(), DomainEvent()])
        publishers = [
            PostgresEventPublication(conn, **args) for conn in (first, second)
        ]
        results = await asyncio.wait_for(
            asyncio.gather(*(p.publish_batch(2) for p in publishers)), 10
        )
        assert sorted(results) == [1, 2]
        page = await PostgresEventPublication(first, **args).read_batch()
        assert [row["publication_position"] for row in page] == [1, 2, 3]
        assert [row["stream_version"] for row in page] == [1, 2, 3]
        assert await publishers[1].publish_batch() == 0
        assert [
            row["publication_position"] for row in await publishers[1].read_batch(1, 1)
        ] == [2]


async def test_rollback_after_feed_insert_and_committed_reply_loss():
    async with fixture() as (_, _, _, store, _, first, second, args):
        await store.append("stream", [DomainEvent(), DomainEvent()])

        class FailUpdate:
            def __init__(self, conn):
                self.conn = conn

            def __getattr__(self, name):
                return getattr(self.conn, name)

            async def fetchval(self, query, *params):
                if query.startswith("UPDATE "):
                    raise OSError("private details")
                return await self.conn.fetchval(query, *params)

        with pytest.raises(EventStoreError, match="outcome unknown") as exc:
            await PostgresEventPublication(FailUpdate(first), **args).publish_batch()
        assert "private" not in str(exc.value)
        recovered = PostgresEventPublication(second, **args)
        assert await recovered.read_batch() == []
        assert await recovered.publish_batch() == 2

        class LostCommit(FailUpdate):
            fetchval = first.fetchval

            @asynccontextmanager
            async def transaction(self, **kwargs):
                async with self.conn.transaction(**kwargs):
                    yield
                raise OSError("private commit reply")

        await store.append("other", [DomainEvent()])
        with pytest.raises(EventStoreError, match="outcome unknown"):
            await PostgresEventPublication(LostCommit(first), **args).publish_batch()
        assert await recovered.publish_batch() == 0
        assert [
            row["publication_position"] for row in await recovered.read_batch()
        ] == [1, 2, 3]


async def test_source_rollback_and_existing_transaction_rejected():
    async with fixture() as (_, provider, _, store, _, first, _, args):
        pub = PostgresEventPublication(first, **args)
        with pytest.raises(RuntimeError, match="abort"):  # noqa: PT012 — abort an actual transaction
            async with provider.transaction():
                await store.append("lost", [DomainEvent()])
                assert await pub.publish_batch() == 0
                raise RuntimeError("abort")
        assert await pub.publish_batch() == 0
        async with first.transaction():
            with pytest.raises(EventStoreError, match="dedicated idle"):
                await pub.publish_batch()
            with pytest.raises(EventStoreError, match="dedicated idle"):
                await pub.read_batch()
        await store.append("live", [DomainEvent()])
        assert await pub.publish_batch() == 1
        page = await pub.read_batch()
        assert page[0]["source_sequence"] == 2
        assert page[0]["publication_position"] == 1


async def test_blocked_publisher_sees_preceding_commit_and_writer_does_not_wait():
    async with fixture() as (admin, _, _, slow, fast, first, second, args):
        await slow.append("one", [DomainEvent()])
        inserted, release = asyncio.Event(), asyncio.Event()

        class PauseAfterInsert:
            def __getattr__(self, name):
                return getattr(first, name)

            async def fetchval(self, query, *params):
                result = await first.fetchval(query, *params)
                if query.startswith("WITH inserted"):
                    inserted.set()
                    await release.wait()
                return result

        publisher_a = PostgresEventPublication(PauseAfterInsert(), **args)
        publisher_b = PostgresEventPublication(second, **args)
        task_a = asyncio.create_task(publisher_a.publish_batch())
        task_b = None
        try:
            await asyncio.wait_for(inserted.wait(), 5)
            # The publication lock is not taken by ordinary append transactions.
            await asyncio.wait_for(fast.append("two", [DomainEvent()]), 5)
            task_b = asyncio.create_task(publisher_b.publish_batch())

            async def wait_for_block():
                while not await admin.fetchval(
                    "SELECT $1::int = ANY(pg_blocking_pids($2::int))",
                    first.get_server_pid(),
                    second.get_server_pid(),
                ):
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(wait_for_block(), 5)
            assert not task_b.done()
            release.set()
            assert await asyncio.wait_for(task_a, 5) == 1
            assert await asyncio.wait_for(task_b, 5) == 1
            page = await publisher_b.read_batch()
            assert [row["publication_position"] for row in page] == [1, 2]
            assert [row["stream_id"] for row in page] == ["one", "two"]
        finally:
            release.set()
            await asyncio.gather(
                *(task for task in (task_a, task_b) if task is not None),
                return_exceptions=True,
            )


async def test_cancelled_publisher_rolls_back_and_next_publisher_recovers():
    async with fixture() as (_, _, _, store, _, first, second, args):
        await store.append("one", [DomainEvent()])
        inserted = asyncio.Event()

        class Pause:
            def __getattr__(self, name):
                return getattr(first, name)

            async def fetchval(self, query, *params):
                result = await first.fetchval(query, *params)
                if query.startswith("WITH inserted"):
                    inserted.set()
                    await asyncio.Event().wait()
                return result

        task = asyncio.create_task(
            PostgresEventPublication(Pause(), **args).publish_batch()
        )
        await asyncio.wait_for(inserted.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert first.is_closed()
        publisher = PostgresEventPublication(second, **args)
        assert await publisher.read_batch() == []
        assert await publisher.publish_batch() == 1
        assert (await publisher.read_batch())[0]["publication_position"] == 1


async def test_audit_cutover_snapshot_and_corrupt_feed():
    async with fixture() as (admin, _, _, store, _, first, _, args):
        publisher = PostgresEventPublication(first, **args)
        await store.append("one", [DomainEvent(), DomainEvent()])
        audit = await publisher.audit()
        assert (
            audit.source_count,
            audit.published_count,
            audit.pending_count,
            audit.last_position,
        ) == (2, 0, 2, 0)
        assert await publisher.publish_batch() == 2
        audit = await publisher.audit()
        assert (
            audit.source_count,
            audit.published_count,
            audit.pending_count,
            audit.last_position,
        ) == (2, 2, 0, 2)
        with pytest.raises(asyncpg.ForeignKeyViolationError):
            await admin.execute(
                f'DELETE FROM "{args["events_table"]}" WHERE global_sequence = 1'
            )
        await admin.execute(f'DELETE FROM "{args["feed_table"]}" WHERE position = 1')
        with pytest.raises(EventStoreError, match="Inconsistent"):
            await publisher.audit()
        with pytest.raises(EventStoreError, match="publication page"):
            await publisher.read_batch()
        with pytest.raises(EventStoreError, match="ahead"):
            await publisher.read_batch(3)


async def test_outbox_outer_transaction_becomes_visible_only_after_commit():
    from quadkit.events.stores.outbox import OutboxEventStore

    async with fixture() as (admin, provider, _, store, _, first, _, args):
        outbox = "out_" + uuid4().hex
        await admin.execute(
            f'CREATE TABLE "{outbox}" (event_id TEXT PRIMARY KEY, event_type TEXT NOT NULL, '
            "event_data TEXT NOT NULL, metadata TEXT NOT NULL, timestamp TEXT NOT NULL, status TEXT NOT NULL)"
        )
        try:
            publisher = PostgresEventPublication(first, **args)
            async with provider.transaction():
                await OutboxEventStore(store, outbox).append("s", [DomainEvent()])
                assert await publisher.publish_batch() == 0
            assert await publisher.publish_batch() == 1
            assert (await publisher.audit()).pending_count == 0
            assert len(await publisher.read_batch()) == 1
        finally:
            await admin.execute(f'DROP TABLE "{outbox}"')


@pytest.mark.parametrize("target", ["feed_table", "counter_table"])
async def test_trigger_suppressed_mutation_rolls_back_batch(target):
    async with fixture() as (admin, _, _, store, _, first, _, args):
        await store.append("stream", [DomainEvent()])
        function, trigger = "f_" + uuid4().hex, "t_" + uuid4().hex
        action = "INSERT" if target == "feed_table" else "UPDATE"
        await admin.execute(
            f'CREATE FUNCTION "{function}"() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NULL; END $$'
        )
        try:
            await admin.execute(
                f'CREATE TRIGGER "{trigger}" BEFORE {action} ON "{args[target]}" FOR EACH ROW EXECUTE FUNCTION "{function}"()'
            )
            publisher = PostgresEventPublication(first, **args)
            with pytest.raises(EventStoreError, match="acknowledgement"):
                await publisher.publish_batch()
            audit = await publisher.audit()
            assert audit.pending_count == 1
            assert audit.published_count == 0
            await admin.execute(f'DROP TRIGGER "{trigger}" ON "{args[target]}"')
            assert await publisher.publish_batch() == 1
        finally:
            await admin.execute(f'DROP FUNCTION IF EXISTS "{function}"() CASCADE')


async def test_typed_adapter_and_real_checkpoint_resume_after_late_commit():
    from uuid import UUID

    from quadkit.events.messages.event import Event
    from quadkit.events.stores.checkpoints import SqlCheckpointStore
    from quadkit.events.stores.postgres.published_store import (
        PostgresPublishedEventStore,
    )
    from quadkit.events.streaming.subscriber import EventSubscriber
    from quadkit.serialization import loads

    class Created(Event):
        pass

    class Serializer:
        def serialize(self, event):
            return {"label": event.label, "occurred_at": event.occurred_at.isoformat()}

        def deserialize(self, event_type, data):
            assert event_type == "Created"
            content = loads(data)
            # Event metadata deliberately differs: the adapter stamps the row's
            # persisted identity/version and publication position.
            return Created(
                label=content["label"], occurred_at=content["occurred_at"], version=99
            )

    async with fixture() as (admin, slow_provider, _, slow, fast, first, second, args):
        checkpoints_table = "cp_" + uuid4().hex
        await admin.execute(
            f'CREATE TABLE "{checkpoints_table}" (name TEXT PRIMARY KEY, position BIGINT NOT NULL, updated_at TIMESTAMPTZ NOT NULL)'
        )
        await admin.execute(
            f'CREATE TABLE "{checkpoints_table}_locks" (name TEXT PRIMARY KEY, owner TEXT NOT NULL, expires_at DOUBLE PRECISION NOT NULL)'
        )
        saved = asyncio.Event()

        class Checkpoints(SqlCheckpointStore):
            async def save_checkpoint(self, name, position):
                await super().save_checkpoint(name, position)
                saved.set()

        checkpoints = Checkpoints(admin, checkpoints_table)
        pub = PostgresEventPublication(first, **args)
        fast.event_serializer = slow.event_serializer = Serializer()
        reader = PostgresEventPublication(second, **args)
        store = PostgresPublishedEventStore(fast, reader)
        seen = []
        subscriber1 = subscriber2 = None
        replacement = None
        slow_event, fast_event = Created(label="slow"), Created(label="fast")
        try:
            with pytest.raises(EventStoreError, match="cursor can skip"):
                await EventSubscriber(event_store=store).subscribe(
                    "unsafe", lambda _: None
                )
            async with slow_provider.transaction():
                await slow.append("slow", [slow_event])
                await store.append("fast", [fast_event])
                assert await pub.publish_batch() == 1
                subscriber1 = EventSubscriber(
                    event_store=store,
                    checkpoint_store=checkpoints,
                    checkpoint_interval=1,
                    allow_unsafe_sequence_cursors=True,
                )
                await subscriber1.subscribe("pub-v1-items", seen.append, group_id="g")
                await subscriber1.start()
                await asyncio.wait_for(saved.wait(), 10)
                await subscriber1.stop()
                assert [event.label for event in seen] == ["fast"]
                assert seen[0].event_id == fast_event.event_id
                assert isinstance(seen[0].event_id, UUID)
                assert seen[0].version == 1
                assert seen[0].stream_id == "fast"
                assert seen[0].sequence_number == 1
                assert seen[0].occurred_at.utcoffset() is not None
                assert await checkpoints.get_checkpoint("sub:g:pub-v1-items") == 1
            assert await pub.publish_batch() == 1
            saved.clear()
            # A stopped consumer may have cancelled an in-flight read. A new
            # reader owns a fresh connection, regardless of where stop landed.
            await second.close()
            replacement = await asyncpg.connect(os.environ["QUADKIT_TEST_POSTGRES_URL"])
            store = PostgresPublishedEventStore(
                fast, PostgresEventPublication(replacement, **args)
            )
            subscriber2 = EventSubscriber(
                event_store=store,
                checkpoint_store=checkpoints,
                checkpoint_interval=1,
                allow_unsafe_sequence_cursors=True,
            )
            subscription = await subscriber2.subscribe(
                "pub-v1-items", seen.append, group_id="g"
            )
            assert subscription.position == 1
            await subscriber2.start()
            await asyncio.wait_for(saved.wait(), 10)
            await subscriber2.stop()
            assert [event.label for event in seen] == ["fast", "slow"]
            assert [event.sequence_number for event in seen] == [1, 2]
            assert seen[1].event_id == slow_event.event_id
            assert await checkpoints.get_checkpoint("sub:g:pub-v1-items") == 2
            verification_store = PostgresPublishedEventStore(fast, pub)
            assert [
                event.label
                async for event in verification_store.stream_by_type(["Created"], 1)
            ] == ["slow"]
            assert [
                event.label for event in await verification_store.read_all(2, 1)
            ] == ["slow"]
        finally:
            if subscriber1 is not None:
                await subscriber1.stop()
            if subscriber2 is not None:
                await subscriber2.stop()
            if replacement is not None:
                await replacement.close()
            await admin.execute(f'DROP TABLE IF EXISTS "{checkpoints_table}_locks"')
            await admin.execute(f'DROP TABLE IF EXISTS "{checkpoints_table}"')


@pytest.mark.parametrize("cancel_phase", ["begin", "commit"])
async def test_cancelled_transaction_entry_or_commit_discards_connection(cancel_phase):
    async with fixture() as (_, _, _, store, _, first, second, args):
        await store.append("s", [DomainEvent()])
        reached = asyncio.Event()

        class PausedTransaction:
            def __init__(self, transaction):
                self.transaction = transaction

            async def __aenter__(self):
                result = await self.transaction.__aenter__()
                if cancel_phase == "begin":
                    reached.set()
                    await asyncio.Event().wait()
                return result

            async def __aexit__(self, *args):
                result = await self.transaction.__aexit__(*args)
                if cancel_phase == "commit":
                    reached.set()
                    await asyncio.Event().wait()
                return result

        class Proxy:
            def __getattr__(self, name):
                return getattr(first, name)

            def transaction(self, **kwargs):
                return PausedTransaction(first.transaction(**kwargs))

        interrupted = PostgresEventPublication(Proxy(), **args)
        task = asyncio.create_task(interrupted.publish_batch())
        await asyncio.wait_for(reached.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert first.is_closed()
        with pytest.raises(EventStoreError, match="must be replaced"):
            await interrupted.publish_batch()
        recovered = PostgresEventPublication(second, **args)
        expected = 1 if cancel_phase == "begin" else 0
        assert await asyncio.wait_for(recovered.publish_batch(), 5) == expected
        assert [
            row["publication_position"] for row in await recovered.read_batch()
        ] == [1]


async def test_generic_events_restore_authoritative_identity_and_time():
    from uuid import UUID

    from quadkit.events.messages.event import Event
    from quadkit.events.stores.postgres.published_store import (
        PostgresPublishedEventStore,
    )

    async with fixture() as (_, _, _, _, fast, first, _, args):
        publication = PostgresEventPublication(first, **args)
        store = PostgresPublishedEventStore(fast, publication)
        original = Event(data={"value": 1}, version=999)
        await store.append("a", [original])
        # Stream reads may be ahead of publication.
        assert len(await store.read("a")) == 1
        assert [event async for event in store.stream_all()] == []
        assert await publication.publish_batch() == 1
        event = await anext(store.stream_all())
        assert event.event_id == original.event_id
        assert isinstance(event.event_id, UUID)
        assert event.version == 1
        assert event.stream_id == "a"
        assert event.sequence_number == 1
        assert event.occurred_at == original.occurred_at
        assert event.data == {"value": 1}


async def test_handler_effect_before_failure_repeats_after_checkpoint_restart():
    from quadkit.events.messages.event import Event
    from quadkit.events.stores.checkpoints import SqlCheckpointStore
    from quadkit.events.stores.postgres.published_store import (
        PostgresPublishedEventStore,
    )
    from quadkit.events.streaming.subscriber import EventSubscriber

    async with fixture() as (admin, _, _, _, source, first, second, args):
        checkpoint_table = "cp_" + uuid4().hex
        await admin.execute(
            f'CREATE TABLE "{checkpoint_table}" (name TEXT PRIMARY KEY, position BIGINT NOT NULL, updated_at TIMESTAMPTZ NOT NULL)'
        )
        await admin.execute(
            f'CREATE TABLE "{checkpoint_table}_locks" (name TEXT PRIMARY KEY, owner TEXT NOT NULL, expires_at DOUBLE PRECISION NOT NULL)'
        )
        failed, saved = asyncio.Event(), asyncio.Event()

        class Checkpoints(SqlCheckpointStore):
            async def save_checkpoint(self, name, position):
                await super().save_checkpoint(name, position)
                if position == 2:
                    saved.set()

        checkpoint = Checkpoints(admin, checkpoint_table)
        publisher = PostgresEventPublication(first, **args)
        store = PostgresPublishedEventStore(
            source, PostgresEventPublication(second, **args)
        )
        seen = []
        first_subscriber = second_subscriber = replacement = None

        async def failing(event):
            seen.append(event.sequence_number)
            if event.sequence_number == 2:
                failed.set()
                raise RuntimeError("handler already performed an effect")

        try:
            await store.append("s", [Event(), Event()])
            assert await publisher.publish_batch() == 2
            first_subscriber = EventSubscriber(
                event_store=store,
                checkpoint_store=checkpoint,
                checkpoint_interval=1,
                allow_unsafe_sequence_cursors=True,
            )
            await first_subscriber.subscribe("pub-v1-failure", failing, group_id="g")
            await first_subscriber.start()
            await asyncio.wait_for(failed.wait(), 10)
            await first_subscriber.stop()
            assert seen == [1, 2]
            assert await checkpoint.get_checkpoint("sub:g:pub-v1-failure") == 1
            await second.close()
            replacement = await asyncpg.connect(os.environ["QUADKIT_TEST_POSTGRES_URL"])
            store2 = PostgresPublishedEventStore(
                source, PostgresEventPublication(replacement, **args)
            )
            second_subscriber = EventSubscriber(
                event_store=store2,
                checkpoint_store=checkpoint,
                checkpoint_interval=1,
                allow_unsafe_sequence_cursors=True,
            )
            await second_subscriber.subscribe(
                "pub-v1-failure",
                lambda event: seen.append(event.sequence_number),
                group_id="g",
            )
            await second_subscriber.start()
            await asyncio.wait_for(saved.wait(), 10)
            await second_subscriber.stop()
            assert seen == [1, 2, 2]
            assert await checkpoint.get_checkpoint("sub:g:pub-v1-failure") == 2
        finally:
            if first_subscriber is not None:
                await first_subscriber.stop()
            if second_subscriber is not None:
                await second_subscriber.stop()
            if replacement is not None:
                await replacement.close()
            await admin.execute(f'DROP TABLE IF EXISTS "{checkpoint_table}_locks"')
            await admin.execute(f'DROP TABLE IF EXISTS "{checkpoint_table}"')


@pytest.mark.parametrize("operation", ["read_batch", "audit"])
async def test_cancelled_reader_transaction_entry_invalidates_connection(operation):
    async with fixture() as (_, _, _, _, _, first, second, args):
        reached = asyncio.Event()

        class PausedTransaction:
            def __init__(self, transaction):
                self.transaction = transaction

            async def __aenter__(self):
                await self.transaction.__aenter__()
                reached.set()
                await asyncio.Event().wait()

            async def __aexit__(self, *args):
                return await self.transaction.__aexit__(*args)

        class Proxy:
            def __getattr__(self, name):
                return getattr(first, name)

            def transaction(self, **kwargs):
                return PausedTransaction(first.transaction(**kwargs))

        cancelled = PostgresEventPublication(Proxy(), **args)
        task = asyncio.create_task(getattr(cancelled, operation)())
        await asyncio.wait_for(reached.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert first.is_closed()
        with pytest.raises(EventStoreError, match="must be replaced"):
            await cancelled.audit()
        assert (
            await PostgresEventPublication(second, **args).audit()
        ).last_position == 0


@pytest.mark.parametrize("outcome", ["returns", "raises", "store_error"])
async def test_swallowed_cancellation_during_source_scan_rolls_back_and_invalidates(
    outcome,
):
    async with fixture() as (_, _, _, store, _, first, second, args):
        await store.append("work", [DomainEvent()])
        blocked = asyncio.Event()

        class SwallowSourceScan:
            def __getattr__(self, name):
                return getattr(first, name)

            async def fetch(self, query, *params):
                rows = await first.fetch(query, *params)
                blocked.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    if outcome == "raises":
                        raise RuntimeError("private driver failure") from None
                    if outcome == "store_error":
                        raise EventStoreError("private driver failure") from None
                    return rows

        publisher = PostgresEventPublication(SwallowSourceScan(), **args)
        running = asyncio.create_task(publisher.publish_batch())
        await asyncio.wait_for(blocked.wait(), 5)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        with pytest.raises(EventStoreError, match="replaced"):
            await publisher.publish_batch()
        fresh = PostgresEventPublication(second, **args)
        assert (await fresh.audit()).pending_count == 1
        assert await fresh.publish_batch() == 1
        assert len(await fresh.read_batch()) == 1


async def test_swallowed_cancellation_after_commit_does_not_report_success():
    async with fixture() as (_, _, _, store, _, first, second, args):
        await store.append("work", [DomainEvent()])
        committed = asyncio.Event()

        class SwallowCommittedReply:
            def __getattr__(self, name):
                return getattr(first, name)

            @asynccontextmanager
            async def transaction(self, **kwargs):
                async with first.transaction(**kwargs):
                    yield
                committed.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    return

        publisher = PostgresEventPublication(SwallowCommittedReply(), **args)
        running = asyncio.create_task(publisher.publish_batch())
        await asyncio.wait_for(committed.wait(), 5)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        with pytest.raises(EventStoreError, match="replaced"):
            await publisher.publish_batch()
        fresh = PostgresEventPublication(second, **args)
        assert await fresh.publish_batch() == 0
        assert len(await fresh.read_batch()) == 1


@pytest.mark.parametrize("operation", ["read_batch", "audit"])
@pytest.mark.parametrize("stage", ["query", "transaction_exit"])
async def test_swallowed_read_cancellation_invalidates_connection(operation, stage):
    async with fixture() as (_, _, _, store, _, first, second, args):
        await store.append("work", [DomainEvent()])
        fresh = PostgresEventPublication(second, **args)
        assert await fresh.publish_batch() == 1
        reached = asyncio.Event()

        class SwallowRead:
            def __getattr__(self, name):
                return getattr(first, name)

            async def pause(self, value):
                reached.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    return value

            async def fetch(self, query, *params):
                value = await first.fetch(query, *params)
                return await self.pause(value) if stage == "query" else value

            async def fetchrow(self, query, *params):
                value = await first.fetchrow(query, *params)
                return await self.pause(value) if stage == "query" else value

            @asynccontextmanager
            async def transaction(self, **kwargs):
                async with first.transaction(**kwargs):
                    yield
                if stage == "transaction_exit":
                    await self.pause(None)

        publisher = PostgresEventPublication(SwallowRead(), **args)
        running = asyncio.create_task(getattr(publisher, operation)())
        await asyncio.wait_for(reached.wait(), 5)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        with pytest.raises(EventStoreError, match="replaced"):
            await publisher.audit()
        assert len(await fresh.read_batch()) == 1


@pytest.mark.parametrize("stage", ["entry", "counter", "insert", "update"])
async def test_swallowed_publish_cancellation_at_transaction_boundaries(stage):
    async with fixture() as (_, _, _, store, _, first, second, args):
        await store.append("work", [DomainEvent()])
        reached = asyncio.Event()

        class SwallowWrite:
            def __getattr__(self, name):
                return getattr(first, name)

            async def pause(self, value):
                reached.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    return value

            async def fetchval(self, query, *params):
                value = await first.fetchval(query, *params)
                if (
                    (stage == "counter" and query.startswith("SELECT position"))
                    or (stage == "insert" and query.startswith("WITH inserted"))
                    or (stage == "update" and query.startswith("UPDATE"))
                ):
                    return await self.pause(value)
                return value

            @asynccontextmanager
            async def transaction(self, **kwargs):
                async with first.transaction(**kwargs):
                    if stage == "entry":
                        await self.pause(None)
                    yield

        publisher = PostgresEventPublication(SwallowWrite(), **args)
        running = asyncio.create_task(publisher.publish_batch())
        await asyncio.wait_for(reached.wait(), 5)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        fresh = PostgresEventPublication(second, **args)
        audit = await fresh.audit()
        assert audit.published_count == 0
        assert audit.pending_count == 1
        assert await fresh.publish_batch() == 1
