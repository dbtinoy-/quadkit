"""PostgreSQL fenced claims and same-transaction effects with real connections."""

import asyncio
from contextlib import asynccontextmanager
from hashlib import sha256
import os
from uuid import uuid4

import asyncpg
import pytest

from quadkit.contracts.domain import DomainEvent
from quadkit.events.exceptions import EventStoreError
from quadkit.events.stores.postgres import PostgresEventStore, PostgresEventStoreConfig
from quadkit.events.stores.postgres.publication import PostgresEventPublication
from quadkit.events.stores.postgres.publication_schema import install_publication_schema
from quadkit.events.stores.postgres.transactional_consumer import (
    FencedPublicationConsumer,
    install_fenced_checkpoint_schema,
)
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
    events, feed, counter, cp, meta, effects = (
        f"{name}_{suffix}" for name in ("evt", "feed", "ctr", "cp", "meta", "effects")
    )
    admin, first, second = (
        await asyncpg.connect(url),
        await asyncpg.connect(url),
        await asyncpg.connect(url),
    )
    provider = PostgresProvider(url)
    await provider.connect()
    try:
        await admin.execute(
            f'CREATE TABLE "{events}" (global_sequence BIGSERIAL PRIMARY KEY, stream_id TEXT NOT NULL, stream_version INTEGER NOT NULL, event_id TEXT NOT NULL, event_type TEXT NOT NULL, event_data BYTEA NOT NULL, metadata BYTEA NOT NULL, timestamp TIMESTAMPTZ, UNIQUE(stream_id,stream_version))'
        )
        await install_publication_schema(
            admin, events_table=events, feed_table=feed, counter_table=counter
        )
        await admin.execute(f'CREATE TABLE "{effects}" (position BIGINT PRIMARY KEY)')
        feed_id = uuid4()
        args = {
            "events_table": events,
            "feed_table": feed,
            "counter_table": counter,
            "checkpoint_table": cp,
            "metadata_table": meta,
            "feed_id": feed_id,
        }
        await install_fenced_checkpoint_schema(admin, **args)
        store = PostgresEventStore(
            PostgresEventStoreConfig(events_table=events), provider
        )
        publisher = PostgresEventPublication(
            admin, events_table=events, feed_table=feed, counter_table=counter
        )
        yield admin, first, second, store, publisher, args, effects
    finally:
        await first.close()
        await second.close()
        await provider.disconnect()
        for table in (cp, meta, effects, feed, counter, events):
            await admin.execute(f'DROP TABLE IF EXISTS "{table}" CASCADE')
        digest = sha256(f"public:{events}".encode()).hexdigest()[:24]
        await admin.execute(f'DROP FUNCTION IF EXISTS "quadkit_pub_guard_{digest}"()')
        await admin.close()


async def test_atomic_claim_process_release_and_fencing():
    async with fixture() as (admin, first, second, store, publisher, args, effects):
        await store.append("s", [DomainEvent(), DomainEvent()])
        assert await publisher.publish_batch() == 2
        a, b = (
            FencedPublicationConsumer(first, **args),
            FencedPublicationConsumer(second, **args),
        )
        claims = await asyncio.gather(
            a.claim("projection", uuid4()), b.claim("projection", uuid4())
        )
        assert sum(item is not None for item in claims) == 1
        idx = 0 if claims[0] else 1
        winner, other, lease = (a, b, claims[0]) if idx == 0 else (b, a, claims[1])
        assert lease is not None
        assert lease.token == 1
        assert lease.position == 0

        async def handler(conn, event):
            await conn.execute(
                f'INSERT INTO "{effects}" VALUES ($1)', event["publication_position"]
            )

        assert await winner.process_next(lease, 0, handler) == 1
        assert await winner.process_next(lease, 1, handler) == 2
        assert await winner.process_next(lease, 2, handler) is None
        renewed = await winner.renew(lease)
        assert renewed.position == 2
        await winner.release(lease)
        replacement = await other.claim("projection", uuid4())
        assert replacement is not None
        assert replacement.token == 2
        assert replacement.position == 2
        with pytest.raises(EventStoreError, match="no longer owned"):
            await winner.process_next(lease, 2, handler)
        with pytest.raises(EventStoreError, match="no longer owned"):
            await winner.release(lease)
        assert await admin.fetchval(f'SELECT count(*) FROM "{effects}"') == 2


async def test_handler_error_and_expiry_roll_back_effect_and_checkpoint():
    async with fixture() as (admin, first, second, store, publisher, args, effects):
        await store.append("s", [DomainEvent()])
        await publisher.publish_batch()
        consumer = FencedPublicationConsumer(first, **args)
        lease = await consumer.claim("p", uuid4(), 1)
        assert lease is not None

        async def fails(conn, row):
            await conn.execute(f'INSERT INTO "{effects}" VALUES (1)')
            raise ValueError("private handler details")

        with pytest.raises(EventStoreError, match="outcome unknown") as exc:
            await consumer.process_next(lease, 0, fails)
        assert "private" not in str(exc.value)
        assert await admin.fetchval(f'SELECT count(*) FROM "{effects}"') == 0
        assert (
            await admin.fetchval(
                f'SELECT position FROM "{args["checkpoint_table"]}" WHERE name=$1', "p"
            )
            == 0
        )
        # Force expiration while holding the claim's row lock and ensure the
        # clock is read only after the waiter obtains that lock.
        other = FencedPublicationConsumer(second, **args)
        async with admin.transaction():
            await admin.fetchval(
                f'SELECT name FROM "{args["checkpoint_table"]}" WHERE name=$1 FOR UPDATE',
                "p",
            )
            task = asyncio.create_task(other.renew(lease))

            async def blocked():
                while not await admin.fetchval(
                    "SELECT cardinality(pg_blocking_pids($1)) > 0",
                    second.get_server_pid(),
                ):
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(blocked(), 5)
            await admin.execute(
                f"UPDATE \"{args['checkpoint_table']}\" SET expires_at=clock_timestamp()-interval '1 second' WHERE name=$1",
                "p",
            )
        with pytest.raises(EventStoreError, match="expired or no longer owned"):
            await task
        new = await other.claim("p", uuid4())
        assert new is not None
        assert new.token == 2
        with pytest.raises(EventStoreError, match="expired or no longer owned"):
            await consumer.process_next(lease, 0, fails)


async def test_expiry_during_handler_rolls_back_database_effect():
    async with fixture() as (admin, first, second, store, publisher, args, effects):
        await store.append("s", [DomainEvent()])
        await publisher.publish_batch()
        consumer = FencedPublicationConsumer(first, **args)
        lease = await consumer.claim("p", uuid4(), 0.05)
        assert lease is not None

        async def slow(conn, event):
            await conn.execute(f'INSERT INTO "{effects}" VALUES (1)')
            await conn.execute("SELECT pg_sleep(0.15)")

        with pytest.raises(EventStoreError, match="advance failed"):
            await consumer.process_next(lease, 0, slow)
        assert await admin.fetchval(f'SELECT count(*) FROM "{effects}"') == 0
        assert (
            await admin.fetchval(
                f'SELECT position FROM "{args["checkpoint_table"]}" WHERE name=$1', "p"
            )
            == 0
        )
        assert (
            await FencedPublicationConsumer(second, **args).claim("p", uuid4())
            is not None
        )


async def test_cancelled_handler_terminates_connection_and_rolls_back_effect():
    async with fixture() as (admin, first, second, store, publisher, args, effects):
        await store.append("s", [DomainEvent()])
        await publisher.publish_batch()
        consumer = FencedPublicationConsumer(first, **args)
        lease = await consumer.claim("p", uuid4())
        assert lease is not None
        inserted = asyncio.Event()

        async def suspended(conn, event):
            await conn.execute(f'INSERT INTO "{effects}" VALUES (1)')
            inserted.set()
            await asyncio.Event().wait()

        task = asyncio.create_task(consumer.process_next(lease, 0, suspended))
        await asyncio.wait_for(inserted.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert first.is_closed()
        assert await admin.fetchval(f'SELECT count(*) FROM "{effects}"') == 0
        with pytest.raises(EventStoreError, match="must be replaced"):
            await consumer.renew(lease)
        recovery = FencedPublicationConsumer(second, **args)

        async def succeeds(conn, row):
            await conn.execute(f'INSERT INTO "{effects}" VALUES (1)')

        assert await recovery.process_next(lease, 0, succeeds) == 1


async def test_feed_epoch_and_relation_replacement_fail_closed():
    async with fixture() as (admin, first, _, store, publisher, args, _):
        wrong = FencedPublicationConsumer(first, **{**args, "feed_id": uuid4()})
        with pytest.raises(EventStoreError, match="identity"):
            await wrong.claim("p", uuid4())
        consumer = FencedPublicationConsumer(first, **args)
        lease = await consumer.claim("p", uuid4())
        assert lease is not None
        await admin.execute(f'DROP TABLE "{args["counter_table"]}"')
        await admin.execute(
            f'CREATE TABLE "{args["counter_table"]}" (id SMALLINT PRIMARY KEY, position BIGINT NOT NULL)'
        )
        await admin.execute(f'INSERT INTO "{args["counter_table"]}" VALUES (1,0)')
        with pytest.raises(EventStoreError, match="identity"):
            await consumer.renew(lease)


async def test_concurrent_processing_rechecks_position_after_lock():
    async with fixture() as (admin, first, second, store, publisher, args, effects):
        await store.append("s", [DomainEvent()])
        await publisher.publish_batch()
        a, b = (
            FencedPublicationConsumer(first, **args),
            FencedPublicationConsumer(second, **args),
        )
        lease = await a.claim("p", uuid4())
        assert lease is not None
        inside, proceed = asyncio.Event(), asyncio.Event()

        async def handler(conn, row):
            await conn.execute(f'INSERT INTO "{effects}" VALUES (1)')
            inside.set()
            await proceed.wait()

        first_task = asyncio.create_task(a.process_next(lease, 0, handler))
        await asyncio.wait_for(inside.wait(), 5)
        second_task = asyncio.create_task(b.process_next(lease, 0, handler))
        try:

            async def blocked():
                while not await admin.fetchval(
                    "SELECT cardinality(pg_blocking_pids($1)) > 0",
                    second.get_server_pid(),
                ):
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(blocked(), 5)
        finally:
            proceed.set()
        assert await asyncio.wait_for(first_task, 5) == 1
        with pytest.raises(EventStoreError, match="position changed"):
            await asyncio.wait_for(second_task, 5)
        assert await admin.fetchval(f'SELECT count(*) FROM "{effects}"') == 1


async def test_lost_commit_ack_reconciles_by_checkpoint_not_blind_retry():
    async with fixture() as (admin, first, second, store, publisher, args, effects):
        await store.append("s", [DomainEvent()])
        await publisher.publish_batch()

        class LostCommit:
            def __init__(self, conn):
                self.conn = conn
                self.lose = False

            def __getattr__(self, name):
                return getattr(self.conn, name)

            @asynccontextmanager
            async def transaction(self, **kwargs):
                async with self.conn.transaction(**kwargs):
                    yield
                if self.lose:
                    self.lose = False
                    raise OSError("private commit acknowledgement")

        wrapper = LostCommit(first)
        consumer = FencedPublicationConsumer(wrapper, **args)
        lease = await consumer.claim("p", uuid4())
        assert lease is not None

        async def handler(conn, event):
            await conn.execute(f'INSERT INTO "{effects}" VALUES (1)')

        wrapper.lose = True
        with pytest.raises(EventStoreError, match="outcome unknown") as exc:
            await consumer.process_next(lease, 0, handler)
        assert "private" not in str(exc.value)
        recovery = FencedPublicationConsumer(second, **args)
        renewed = await recovery.renew(lease)
        assert renewed.position == 1
        with pytest.raises(EventStoreError, match="position changed"):
            await recovery.process_next(lease, 0, handler)
        assert await admin.fetchval(f'SELECT count(*) FROM "{effects}"') == 1


async def test_missing_feed_counter_regression_and_suppressed_checkpoint_update_fail_closed():
    async with fixture() as (admin, first, _, store, publisher, args, effects):
        await store.append("s", [DomainEvent()])
        await publisher.publish_batch()
        consumer = FencedPublicationConsumer(first, **args)
        lease = await consumer.claim("p", uuid4())
        assert lease is not None

        async def handler(conn, event):
            await conn.execute(f'INSERT INTO "{effects}" VALUES (1)')

        # An administrative trigger suppressing checkpoint updates must cause rollback.
        await admin.execute(
            f"""CREATE FUNCTION "{effects}_suppress"() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NULL; END $$"""
        )
        try:
            await admin.execute(
                f"""CREATE TRIGGER suppress BEFORE UPDATE ON "{args["checkpoint_table"]}" FOR EACH ROW EXECUTE FUNCTION "{effects}_suppress"()"""
            )
            with pytest.raises(EventStoreError, match="advance failed"):
                await consumer.process_next(lease, 0, handler)
            assert await admin.fetchval(f'SELECT count(*) FROM "{effects}"') == 0
            await admin.execute(
                f'DROP TRIGGER suppress ON "{args["checkpoint_table"]}"'
            )
        finally:
            await admin.execute(f'DROP FUNCTION "{effects}_suppress"() CASCADE')
        assert await consumer.process_next(lease, 0, handler) == 1
        await admin.execute(f'UPDATE "{args["counter_table"]}" SET position=0')
        with pytest.raises(EventStoreError, match="ahead"):
            await consumer.process_next(lease, 1, handler)
        await admin.execute(f'UPDATE "{args["counter_table"]}" SET position=2')
        with pytest.raises(EventStoreError, match="Missing or invalid"):
            await consumer.process_next(lease, 1, handler)


async def test_checkpoint_install_collision_rolls_back_all_created_objects():
    async with fixture() as (admin, _, _, _, _, args, _):
        other = {
            **args,
            "checkpoint_table": f"other_{uuid4().hex}",
            "metadata_table": args["metadata_table"],
        }
        with pytest.raises(EventStoreError, match="installation failed"):
            await install_fenced_checkpoint_schema(admin, **other)
        assert (
            await admin.fetchval("SELECT to_regclass($1)", other["checkpoint_table"])
            is None
        )
        assert (
            await admin.fetchval(f'SELECT feed_id FROM "{args["metadata_table"]}"')
            == args["feed_id"]
        )


async def test_ddl_replacement_waits_until_handler_transaction_finishes():
    async with fixture() as (admin, first, second, store, publisher, args, effects):
        await store.append("s", [DomainEvent()])
        await publisher.publish_batch()
        consumer = FencedPublicationConsumer(first, **args)
        lease = await consumer.claim("p", uuid4())
        assert lease is not None
        inside, proceed = asyncio.Event(), asyncio.Event()

        async def handler(conn, event):
            await conn.execute(f'INSERT INTO "{effects}" VALUES (1)')
            inside.set()
            await proceed.wait()

        task = asyncio.create_task(consumer.process_next(lease, 0, handler))
        await asyncio.wait_for(inside.wait(), 5)
        ddl = asyncio.create_task(
            second.execute(
                f'ALTER TABLE "{args["feed_table"]}" ADD COLUMN extra INTEGER'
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
            proceed.set()
        assert await asyncio.wait_for(task, 5) == 1
        await asyncio.wait_for(ddl, 5)


async def test_cancelled_installer_rolls_back_and_discards_exclusive_connection():
    async with fixture() as (admin, first, _, _, _, args, _):
        new_args = {
            **args,
            "checkpoint_table": f"new_cp_{uuid4().hex}",
            "metadata_table": f"new_meta_{uuid4().hex}",
        }
        async with admin.transaction():
            await admin.execute(
                f'LOCK TABLE "{args["events_table"]}" IN ACCESS EXCLUSIVE MODE'
            )
            task = asyncio.create_task(
                install_fenced_checkpoint_schema(first, **new_args)
            )

            async def blocked():
                while not await admin.fetchval(
                    "SELECT cardinality(pg_blocking_pids($1)) > 0",
                    first.get_server_pid(),
                ):
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(blocked(), 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert first.is_closed()
        assert (
            await admin.fetchval("SELECT to_regclass($1)", new_args["checkpoint_table"])
            is None
        )
        assert (
            await admin.fetchval("SELECT to_regclass($1)", new_args["metadata_table"])
            is None
        )


async def test_seed_requires_exact_processed_prefix_not_source_sequence_order():
    async with fixture() as (admin, first, second, store, publisher, args, effects):
        async with first.transaction():
            slow = await first.fetchval(
                f"""INSERT INTO "{args["events_table"]}" (stream_id,stream_version,event_id,event_type,event_data,metadata)
                VALUES ('slow',1,'slow','event',$1,$2) RETURNING global_sequence""",
                b"{}",
                b"{}",
            )
            await store.append("fast", [DomainEvent()])
            assert await publisher.publish_batch() == 1
        assert await publisher.publish_batch() == 1
        rows = await publisher.read_batch()
        assert [r["source_sequence"] for r in rows] == [slow + 1, slow]
        consumer = FencedPublicationConsumer(first, **args)
        with pytest.raises(EventStoreError, match="not a feed prefix"):
            await consumer.seed_verified_checkpoint("p", [slow])
        assert (
            await admin.fetchval(f'SELECT count(*) FROM "{args["checkpoint_table"]}"')
            == 0
        )
        with pytest.raises(EventStoreError, match="not a feed prefix"):
            await consumer.seed_verified_checkpoint("p", [slow + 2])
        assert await consumer.seed_verified_checkpoint("all", [slow, slow + 1]) == 2
        assert await consumer.seed_verified_checkpoint("p", [slow + 1]) == 1
        with pytest.raises(EventStoreError, match="already exists"):
            await consumer.seed_verified_checkpoint("p", [slow + 1])
        replacement = FencedPublicationConsumer(second, **args)
        lease = await replacement.claim("p", uuid4())
        assert lease is not None
        assert lease.position == 1
        seen = []

        async def apply(conn, row):
            seen.append(row["source_sequence"])
            await conn.execute(
                f'INSERT INTO "{effects}" VALUES ($1)', row["publication_position"]
            )

        assert await replacement.process_next(lease, 1, apply) == 2
        assert seen == [slow]
        assert await replacement.process_next(lease, 2, apply) is None


async def test_seed_requires_fully_published_consistent_feed():
    async with fixture() as (admin, first, _, store, publisher, args, _):
        consumer = FencedPublicationConsumer(first, **args)
        await store.append("s", [DomainEvent(), DomainEvent()])
        with pytest.raises(EventStoreError, match="incomplete or inconsistent"):
            await consumer.seed_verified_checkpoint("p", [])
        assert await publisher.publish_batch() == 2
        await admin.execute(f'UPDATE "{args["counter_table"]}" SET position=3')
        with pytest.raises(EventStoreError, match="incomplete or inconsistent"):
            await consumer.seed_verified_checkpoint("p", [1])
        assert (
            await admin.fetchval(f'SELECT count(*) FROM "{args["checkpoint_table"]}"')
            == 0
        )
        await admin.execute(f'UPDATE "{args["counter_table"]}" SET position=2')
        assert await consumer.seed_verified_checkpoint("p", []) == 0


async def test_seed_and_claim_race_never_overwrites_existing_checkpoint():
    async with fixture() as (admin, first, second, store, publisher, args, _):
        await store.append("s", [DomainEvent()])
        await publisher.publish_batch()
        a, b = (
            FencedPublicationConsumer(first, **args),
            FencedPublicationConsumer(second, **args),
        )
        outcomes = await asyncio.gather(
            a.seed_verified_checkpoint("p", [1]),
            b.claim("p", uuid4()),
            return_exceptions=True,
        )
        seed, claim = outcomes
        assert isinstance(claim, type(None)) or hasattr(claim, "token")
        assert seed == 1 or isinstance(seed, EventStoreError)
        assert claim is not None
        assert claim.position == (1 if seed == 1 else 0)
        assert (
            await admin.fetchval(f'SELECT count(*) FROM "{args["checkpoint_table"]}"')
            == 1
        )


async def test_seed_locks_writers_until_commit_and_snapshots_manifest():
    async with fixture() as (admin, first, second, store, publisher, args, _):
        await store.append("s", [DomainEvent()])
        await publisher.publish_batch()
        scanned, proceed = asyncio.Event(), asyncio.Event()

        class PauseAudit:
            def __init__(self, conn):
                self.conn = conn

            def __getattr__(self, name):
                return getattr(self.conn, name)

            async def fetchrow(self, query, *params):
                row = await self.conn.fetchrow(query, *params)
                if " AS matched" in query:
                    scanned.set()
                    await proceed.wait()
                return row

        manifest = [1]
        consumer = FencedPublicationConsumer(PauseAudit(first), **args)
        task = asyncio.create_task(consumer.seed_verified_checkpoint("p", manifest))
        await asyncio.wait_for(scanned.wait(), 5)
        manifest.append(2)
        writer = asyncio.create_task(
            second.execute(
                f"""INSERT INTO "{args["events_table"]}" (stream_id,stream_version,event_id,event_type,event_data,metadata) VALUES ('late',1,'late','event',$1,$2)""",
                b"{}",
                b"{}",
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
            assert not writer.done()
        finally:
            proceed.set()
        assert await asyncio.wait_for(task, 5) == 1
        await asyncio.wait_for(writer, 5)
        assert (await publisher.audit()).pending_count == 1


async def test_seed_lost_commit_reply_is_reconciled_without_overwrite():
    async with fixture() as (admin, first, second, store, publisher, args, _):
        await store.append("s", [DomainEvent()])
        await publisher.publish_batch()

        class LostCommit:
            def __init__(self, conn):
                self.conn = conn

            def __getattr__(self, name):
                return getattr(self.conn, name)

            @asynccontextmanager
            async def transaction(self, **kwargs):
                async with self.conn.transaction(**kwargs):
                    yield
                raise OSError("private lost reply")

        with pytest.raises(EventStoreError, match="outcome unknown") as exc:
            await FencedPublicationConsumer(
                LostCommit(first), **args
            ).seed_verified_checkpoint("p", [1])
        assert "private" not in str(exc.value)
        recovery = FencedPublicationConsumer(second, **args)
        with pytest.raises(EventStoreError, match="already exists"):
            await recovery.seed_verified_checkpoint("p", [1])
        lease = await recovery.claim("p", uuid4())
        assert lease is not None
        assert lease.position == 1


async def test_seed_cancellation_waiting_for_writer_releases_locks():
    async with fixture() as (admin, first, second, _, _, args, _):
        consumer = FencedPublicationConsumer(first, **args)
        async with second.transaction():
            await second.execute(
                f"""INSERT INTO "{args["events_table"]}" (stream_id,stream_version,event_id,event_type,event_data,metadata) VALUES ('pending',1,'pending','event',$1,$2)""",
                b"{}",
                b"{}",
            )
            task = asyncio.create_task(consumer.seed_verified_checkpoint("p", []))

            async def blocked():
                while not await admin.fetchval(
                    "SELECT cardinality(pg_blocking_pids($1)) > 0",
                    first.get_server_pid(),
                ):
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(blocked(), 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert first.is_closed()
        assert (
            await admin.fetchval(f'SELECT count(*) FROM "{args["checkpoint_table"]}"')
            == 0
        )


async def test_seed_audit_sees_writer_that_commits_while_lock_waits():
    async with fixture() as (admin, first, second, _, publisher, args, _):
        consumer = FencedPublicationConsumer(first, **args)
        async with second.transaction():
            await second.execute(
                f"""INSERT INTO "{args["events_table"]}" (stream_id,stream_version,event_id,event_type,event_data,metadata) VALUES ('pending',1,'pending','event',$1,$2)""",
                b"{}",
                b"{}",
            )
            task = asyncio.create_task(consumer.seed_verified_checkpoint("p", []))

            async def blocked():
                while not await admin.fetchval(
                    "SELECT cardinality(pg_blocking_pids($1)) > 0",
                    first.get_server_pid(),
                ):
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(blocked(), 5)
        with pytest.raises(EventStoreError, match="incomplete or inconsistent"):
            await task
        assert (
            await admin.fetchval(f'SELECT count(*) FROM "{args["checkpoint_table"]}"')
            == 0
        )
        assert await publisher.publish_batch() == 1
        assert await consumer.seed_verified_checkpoint("p", []) == 0


async def test_seed_rejects_trigger_suppressed_insert():
    async with fixture() as (admin, first, _, _, _, args, effects):
        consumer = FencedPublicationConsumer(first, **args)
        await admin.execute(
            f"""CREATE FUNCTION "{effects}_suppress"() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NULL; END $$"""
        )
        try:
            await admin.execute(
                f"""CREATE TRIGGER suppress BEFORE INSERT ON "{args["checkpoint_table"]}" FOR EACH ROW EXECUTE FUNCTION "{effects}_suppress"()"""
            )
            with pytest.raises(EventStoreError, match="insert was suppressed"):
                await consumer.seed_verified_checkpoint("p", [])
            assert (
                await admin.fetchval(
                    f'SELECT count(*) FROM "{args["checkpoint_table"]}"'
                )
                == 0
            )
        finally:
            await admin.execute(f'DROP FUNCTION "{effects}_suppress"() CASCADE')


async def test_seed_detects_a_deleted_feed_position():
    async with fixture() as (admin, first, _, store, publisher, args, _):
        await store.append("s", [DomainEvent(), DomainEvent(), DomainEvent()])
        await publisher.publish_batch()
        await admin.execute(
            f'ALTER TABLE "{args["feed_table"]}" DISABLE TRIGGER "quadkit_publication_retention"'
        )
        await admin.execute(f'DELETE FROM "{args["feed_table"]}" WHERE position=2')
        await admin.execute(
            f'ALTER TABLE "{args["feed_table"]}" ENABLE TRIGGER "quadkit_publication_retention"'
        )
        consumer = FencedPublicationConsumer(first, **args)
        with pytest.raises(EventStoreError, match="incomplete or inconsistent"):
            await consumer.seed_verified_checkpoint("p", [1])
        assert (
            await admin.fetchval(f'SELECT count(*) FROM "{args["checkpoint_table"]}"')
            == 0
        )


async def test_seed_cancelled_after_insert_rolls_back_and_invalidates_connection():
    async with fixture() as (admin, first, second, store, publisher, args, _):
        await store.append("s", [DomainEvent()])
        await publisher.publish_batch()
        inserted = asyncio.Event()

        class SuspendAfterInsert:
            def __init__(self, conn):
                self.conn = conn

            def __getattr__(self, name):
                return getattr(self.conn, name)

            async def fetchrow(self, query, *params):
                row = await self.conn.fetchrow(query, *params)
                if "RETURNING name, position, token" in query:
                    inserted.set()
                    await asyncio.Event().wait()
                return row

        consumer = FencedPublicationConsumer(SuspendAfterInsert(first), **args)
        task = asyncio.create_task(consumer.seed_verified_checkpoint("p", [1]))
        await asyncio.wait_for(inserted.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert first.is_closed()
        with pytest.raises(EventStoreError, match="must be replaced"):
            await consumer.claim("p", uuid4())
        assert (
            await admin.fetchval(f'SELECT count(*) FROM "{args["checkpoint_table"]}"')
            == 0
        )
        assert (
            await FencedPublicationConsumer(second, **args).seed_verified_checkpoint(
                "p", [1]
            )
            == 1
        )


@pytest.mark.parametrize("outcome", ["returns", "raises"])
async def test_swallowed_handler_cancellation_rolls_back_effect_and_checkpoint(outcome):
    async with fixture() as (admin, first, second, store, publisher, args, effects):
        await store.append("s", [DomainEvent()])
        await publisher.publish_batch()
        consumer = FencedPublicationConsumer(first, **args)
        lease = await consumer.claim("p", uuid4())
        reached = asyncio.Event()

        async def handler(conn, row):
            await conn.execute(f'INSERT INTO "{effects}" VALUES (1)')
            reached.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                if outcome == "raises":
                    raise RuntimeError("handler failed after cancellation") from None
                return

        running = asyncio.create_task(consumer.process_next(lease, 0, handler))
        await asyncio.wait_for(reached.wait(), 5)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        assert first.is_closed()
        assert await admin.fetchval(f'SELECT count(*) FROM "{effects}"') == 0
        assert (
            await admin.fetchval(
                f'SELECT position FROM "{args["checkpoint_table"]}" WHERE name=$1', "p"
            )
            == 0
        )
        with pytest.raises(EventStoreError, match="replaced"):
            await consumer.renew(lease)
        replacement = FencedPublicationConsumer(second, **args)

        async def retry(conn, row):
            await conn.execute(f'INSERT INTO "{effects}" VALUES (1)')

        assert await replacement.process_next(lease, 0, retry) == 1


async def test_swallowed_read_cancellation_never_invokes_handler():
    async with fixture() as (admin, first, second, store, publisher, args, effects):
        await store.append("s", [DomainEvent()])
        await publisher.publish_batch()
        reached = asyncio.Event()
        handled = []

        class SwallowRead:
            def __getattr__(self, name):
                return getattr(first, name)

            async def fetchrow(self, query, *params):
                result = await first.fetchrow(query, *params)
                if "AS highwater" in query:
                    reached.set()
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        return result
                return result

        consumer = FencedPublicationConsumer(SwallowRead(), **args)
        lease = await consumer.claim("p", uuid4())

        async def handler(conn, row):
            handled.append(row)
            await conn.execute(f'INSERT INTO "{effects}" VALUES (1)')

        running = asyncio.create_task(consumer.process_next(lease, 0, handler))
        await asyncio.wait_for(reached.wait(), 5)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        assert handled == []
        assert await admin.fetchval(f'SELECT count(*) FROM "{effects}"') == 0
        assert first.is_closed()
        replacement = FencedPublicationConsumer(second, **args)
        assert await replacement.process_next(lease, 0, handler) == 1


async def test_swallowed_commit_cancellation_reports_unknown_and_requires_reconcile():
    async with fixture() as (admin, first, second, store, publisher, args, effects):
        await store.append("s", [DomainEvent()])
        await publisher.publish_batch()
        reached = asyncio.Event()

        class SwallowCommit:
            armed = False

            def __getattr__(self, name):
                return getattr(first, name)

            @asynccontextmanager
            async def transaction(self, **kwargs):
                async with first.transaction(**kwargs):
                    yield
                if self.armed:
                    reached.set()
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        return

        conn = SwallowCommit()
        consumer = FencedPublicationConsumer(conn, **args)
        lease = await consumer.claim("p", uuid4())
        conn.armed = True

        async def handler(conn, row):
            await conn.execute(f'INSERT INTO "{effects}" VALUES (1)')

        running = asyncio.create_task(consumer.process_next(lease, 0, handler))
        await asyncio.wait_for(reached.wait(), 5)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        assert first.is_closed()
        assert await admin.fetchval(f'SELECT count(*) FROM "{effects}"') == 1
        replacement = FencedPublicationConsumer(second, **args)
        renewed = await replacement.renew(lease)
        assert renewed.position == 1


async def test_swallowed_seed_cancellation_rolls_back_and_allows_reconciliation():
    async with fixture() as (admin, first, second, store, publisher, args, _):
        await store.append("s", [DomainEvent()])
        await publisher.publish_batch()
        reached = asyncio.Event()

        class SwallowSeed:
            def __getattr__(self, name):
                return getattr(first, name)

            async def fetchrow(self, query, *params):
                result = await first.fetchrow(query, *params)
                if "RETURNING name, position, token" in query:
                    reached.set()
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        return result
                return result

        consumer = FencedPublicationConsumer(SwallowSeed(), **args)
        running = asyncio.create_task(consumer.seed_verified_checkpoint("p", [1]))
        await asyncio.wait_for(reached.wait(), 5)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        assert first.is_closed()
        assert (
            await admin.fetchval(f'SELECT count(*) FROM "{args["checkpoint_table"]}"')
            == 0
        )
        assert (
            await FencedPublicationConsumer(second, **args).seed_verified_checkpoint(
                "p", [1]
            )
            == 1
        )


async def test_swallowed_install_cancellation_rolls_back_created_tables():
    async with fixture() as (admin, first, _, _, _, args, _):
        new_args = {
            **args,
            "checkpoint_table": f"new_cp_{uuid4().hex}",
            "metadata_table": f"new_meta_{uuid4().hex}",
        }
        reached = asyncio.Event()

        class SwallowInstall:
            def __getattr__(self, name):
                return getattr(first, name)

            async def execute(self, query, *params):
                result = await first.execute(query, *params)
                if query.startswith("CREATE TABLE"):
                    reached.set()
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        return result
                return result

        running = asyncio.create_task(
            install_fenced_checkpoint_schema(SwallowInstall(), **new_args)
        )
        await asyncio.wait_for(reached.wait(), 5)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        assert first.is_closed()
        assert (
            await admin.fetchval("SELECT to_regclass($1)", new_args["checkpoint_table"])
            is None
        )
        assert (
            await admin.fetchval("SELECT to_regclass($1)", new_args["metadata_table"])
            is None
        )


@pytest.mark.parametrize("operation", ["claim", "renew", "release"])
async def test_swallowed_lease_update_cancellation_rolls_back(operation):
    async with fixture() as (admin, first, second, _, _, args, _):
        reached = asyncio.Event()
        active = False

        class SwallowUpdate:
            def __getattr__(self, name):
                return getattr(first, name)

            async def fetchrow(self, query, *params):
                result = await first.fetchrow(query, *params)
                if active and query.startswith("UPDATE"):
                    reached.set()
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        return result
                return result

            async def fetchval(self, query, *params):
                result = await first.fetchval(query, *params)
                if active and query.startswith("UPDATE"):
                    reached.set()
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        return result
                return result

        consumer = FencedPublicationConsumer(SwallowUpdate(), **args)
        owner = uuid4()
        lease = None if operation == "claim" else await consumer.claim("p", owner, 30)
        active = True
        if operation == "claim":
            call = consumer.claim("p", owner, 30)
        elif operation == "renew":
            call = consumer.renew(lease, 30)
        else:
            call = consumer.release(lease)
        running = asyncio.create_task(call)
        await asyncio.wait_for(reached.wait(), 5)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        assert first.is_closed()
        row = await admin.fetchrow(
            f'SELECT position, token, owner FROM "{args["checkpoint_table"]}" WHERE name=$1',
            "p",
        )
        if operation == "claim":
            assert row is None
            new = await FencedPublicationConsumer(second, **args).claim("p", owner)
            assert new is not None
            assert new.token == 1
        else:
            assert row["owner"] == owner
            assert row["token"] == lease.token
            assert (
                await FencedPublicationConsumer(second, **args).renew(lease)
            ).position == 0


@pytest.mark.parametrize(
    "table_key",
    [
        "events_table",
        "feed_table",
        "counter_table",
        "checkpoint_table",
        "metadata_table",
    ],
)
@pytest.mark.parametrize("flag", ["ENABLE", "FORCE"])
async def test_consumer_refuses_post_install_row_security(table_key, flag):
    async with fixture() as (admin, first, _, store, publisher, args, effects):
        await store.append("s", [DomainEvent()])
        await publisher.publish_batch()
        consumer = FencedPublicationConsumer(first, **args)
        lease = await consumer.claim("p", uuid4())
        await admin.execute(
            f'ALTER TABLE "{args[table_key]}" {flag} ROW LEVEL SECURITY'
        )
        calls = []

        async def handler(conn, row):
            calls.append(row)
            await conn.execute(f'INSERT INTO "{effects}" VALUES (1)')

        with pytest.raises(EventStoreError, match="relations"):
            await consumer.process_next(lease, 0, handler)
        assert calls == []
        assert await admin.fetchval(f'SELECT count(*) FROM "{effects}"') == 0


async def test_consumer_rechecks_row_security_after_waiting_for_relation_lock():
    async with fixture() as (admin, first, _, store, publisher, args, effects):
        await store.append("s", [DomainEvent()])
        await publisher.publish_batch()
        consumer = FencedPublicationConsumer(first, **args)
        lease = await consumer.claim("p", uuid4())
        calls = []

        async def handler(conn, row):
            calls.append(row)
            await conn.execute(f'INSERT INTO "{effects}" VALUES (1)')

        async with admin.transaction():
            await admin.execute(
                f'ALTER TABLE "{args["feed_table"]}" ENABLE ROW LEVEL SECURITY'
            )
            task = asyncio.create_task(consumer.process_next(lease, 0, handler))

            async def wait_for_lock():
                while not await admin.fetchval(
                    "SELECT cardinality(pg_blocking_pids($1)) > 0",
                    first.get_server_pid(),
                ):
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(wait_for_lock(), 5)
        with pytest.raises(EventStoreError, match="relations"):
            await asyncio.wait_for(task, 5)
        assert calls == []
        assert await admin.fetchval(f'SELECT count(*) FROM "{effects}"') == 0


async def test_consumer_refuses_different_current_schema_before_handler():
    async with fixture() as (admin, first, _, store, publisher, args, effects):
        await store.append("s", [DomainEvent()])
        await publisher.publish_batch()
        consumer = FencedPublicationConsumer(first, **args)
        lease = await consumer.claim("p", uuid4())
        schema = f"alternate_{uuid4().hex}"
        await admin.execute(f'CREATE SCHEMA "{schema}"')
        try:
            await first.execute(f'SET search_path TO "{schema}", public')
            calls = []

            async def handler(conn, row):
                calls.append(row)
                await conn.execute(f'INSERT INTO "{effects}" VALUES (1)')

            with pytest.raises(EventStoreError, match="relations"):
                await consumer.process_next(lease, 0, handler)
            assert calls == []
            assert await admin.fetchval(f'SELECT count(*) FROM "{effects}"') == 0
        finally:
            await first.execute("SET search_path TO public")
            await admin.execute(f'DROP SCHEMA "{schema}"')


@pytest.mark.parametrize(
    "corruption",
    ["missing", "duplicate", "schema", "kind", "persistence", "rls", "force_rls"],
)
async def test_consumer_refuses_malformed_catalog_results(corruption):
    async with fixture() as (admin, first, _, _, _, args, _):

        class CorruptCatalog:
            def __getattr__(self, name):
                return getattr(first, name)

            async def fetch(self, query, *params):
                rows = [dict(row) for row in await first.fetch(query, *params)]
                if "current_schema() AS current_schema" in query:
                    if corruption == "missing":
                        return rows[:-1]
                    if corruption == "duplicate":
                        rows[-1] = rows[0]
                    else:
                        rows[0][corruption] = {
                            "schema": "other",
                            "kind": "v",
                            "persistence": "u",
                            "rls": True,
                            "force_rls": True,
                        }[corruption]
                return rows

        consumer = FencedPublicationConsumer(CorruptCatalog(), **args)
        with pytest.raises(EventStoreError, match="relations"):
            await consumer.claim("p", uuid4())
        assert (
            await admin.fetchval(f'SELECT count(*) FROM "{args["checkpoint_table"]}"')
            == 0
        )


@pytest.mark.parametrize("relation", ["events_table", "feed_table", "counter_table"])
async def test_disabled_retention_trigger_refuses_claim_and_processing(relation):
    async with fixture() as (admin, first, _, store, publisher, args, effects):
        await store.append("s", [DomainEvent()])
        await publisher.publish_batch()
        consumer = FencedPublicationConsumer(first, **args)
        lease = await consumer.claim("projection", uuid4())
        assert lease is not None
        await admin.execute(
            f'ALTER TABLE "{args[relation]}" DISABLE TRIGGER quadkit_publication_retention'
        )

        async def handler(conn, event):
            await conn.execute(f'INSERT INTO "{effects}" VALUES (1)')

        with pytest.raises(EventStoreError, match="retention"):
            await consumer.process_next(lease, 0, handler)
        with pytest.raises(EventStoreError, match="retention"):
            await consumer.claim("other", uuid4())
        assert await admin.fetchval(f'SELECT count(*) FROM "{effects}"') == 0
        await admin.execute(
            f'ALTER TABLE "{args[relation]}" ENABLE TRIGGER quadkit_publication_retention'
        )
        assert await consumer.process_next(lease, 0, handler) == 1


async def test_replication_role_and_replaced_trigger_refused():
    async with fixture() as (admin, first, _, _, _, args, _):
        consumer = FencedPublicationConsumer(first, **args)
        await first.execute("SET session_replication_role = replica")
        with pytest.raises(EventStoreError, match="retention"):
            await consumer.claim("projection", uuid4())
        await first.execute("SET session_replication_role = origin")
        events = args["events_table"]
        await admin.execute(f'DROP TRIGGER quadkit_publication_retention ON "{events}"')
        await admin.execute(
            f'CREATE FUNCTION "replacement_{events}"() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NULL; END $$'
        )
        try:
            await admin.execute(
                f'CREATE TRIGGER quadkit_publication_retention BEFORE DELETE ON "{events}" FOR EACH STATEMENT EXECUTE FUNCTION "replacement_{events}"()'
            )
            with pytest.raises(EventStoreError, match="retention"):
                await consumer.claim("projection", uuid4())
        finally:
            await admin.execute(
                f'DROP TRIGGER quadkit_publication_retention ON "{events}"'
            )
            await admin.execute(f'DROP FUNCTION "replacement_{events}"()')


async def test_replaced_retention_function_is_refused():
    async with fixture() as (admin, first, _, _, _, args, _):
        consumer = FencedPublicationConsumer(first, **args)
        digest = sha256(f"public:{args['events_table']}".encode()).hexdigest()[:24]
        function = f"quadkit_pub_guard_{digest}"
        await admin.execute(
            f'CREATE OR REPLACE FUNCTION "{function}"() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NULL; END $$'
        )
        with pytest.raises(EventStoreError, match="retention"):
            await consumer.claim("projection", uuid4())


async def test_concurrent_trigger_disable_waits_for_consumer_transaction():
    async with fixture() as (admin, first, second, store, publisher, args, _):
        await store.append("s", [DomainEvent()])
        await publisher.publish_batch()
        consumer = FencedPublicationConsumer(first, **args)
        lease = await consumer.claim("projection", uuid4())
        entered, release = asyncio.Event(), asyncio.Event()
        assert lease is not None

        async def handler(conn, event):
            entered.set()
            await release.wait()

        task = asyncio.create_task(consumer.process_next(lease, 0, handler))
        await asyncio.wait_for(entered.wait(), 3)
        ddl = asyncio.create_task(
            second.execute(
                f'ALTER TABLE "{args["events_table"]}" DISABLE TRIGGER quadkit_publication_retention'
            )
        )
        try:
            await asyncio.sleep(0.05)
            assert not ddl.done()
            release.set()
            assert await task == 1
            await asyncio.wait_for(ddl, 3)
            with pytest.raises(EventStoreError, match="retention"):
                await consumer.claim("other", uuid4())
        finally:
            release.set()
            await asyncio.gather(task, ddl, return_exceptions=True)


async def test_guard_locks_allow_normal_event_writes_during_handler():
    async with fixture() as (_, first, _, store, publisher, args, _):
        await store.append("before", [DomainEvent()])
        await publisher.publish_batch()
        consumer = FencedPublicationConsumer(first, **args)
        lease = await consumer.claim("projection", uuid4())
        assert lease is not None
        entered, release = asyncio.Event(), asyncio.Event()

        async def handler(conn, event):
            entered.set()
            await release.wait()

        task = asyncio.create_task(consumer.process_next(lease, 0, handler))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            await asyncio.wait_for(store.append("during", [DomainEvent()]), 3)
        finally:
            release.set()
            await asyncio.wait_for(task, 3)


async def test_migration_preview_is_nonmutating_and_seed_rechecks_current_feed():
    async with fixture() as (admin, first, second, store, publisher, args, effects):
        consumer = FencedPublicationConsumer(first, **args)
        await store.append("s", [DomainEvent(), DomainEvent()])
        with pytest.raises(EventStoreError, match="incomplete"):
            await consumer.audit_verified_checkpoint([])
        await publisher.publish_batch()
        rows = await publisher.read_batch()
        first_source, second_source = [r["source_sequence"] for r in rows]
        with pytest.raises(EventStoreError, match="not a feed prefix"):
            await consumer.audit_verified_checkpoint([second_source])
        assert await consumer.audit_verified_checkpoint([first_source]) == (1, 2)
        assert (
            await admin.fetchval(f'SELECT count(*) FROM "{args["checkpoint_table"]}"')
            == 0
        )
        # Preview locks are released; a later write invalidates the earlier audit.
        await store.append("s", [DomainEvent()])
        with pytest.raises(EventStoreError, match="incomplete"):
            await consumer.seed_verified_checkpoint("projection", [first_source])
        assert (
            await admin.fetchval(f'SELECT count(*) FROM "{args["checkpoint_table"]}"')
            == 0
        )
        await publisher.publish_batch()
        assert await consumer.audit_verified_checkpoint([first_source]) == (1, 3)
        assert (
            await consumer.seed_verified_checkpoint("projection", [first_source]) == 1
        )
        with pytest.raises(ValueError, match="duplicate"):
            await consumer.audit_verified_checkpoint([first_source, first_source])


async def test_migration_preview_waits_for_writer_then_audits_committed_rows():
    async with fixture() as (admin, first, second, _, publisher, args, _):
        consumer = FencedPublicationConsumer(first, **args)
        async with second.transaction():
            await second.execute(
                f"""INSERT INTO "{args["events_table"]}" (stream_id,stream_version,event_id,event_type,event_data,metadata) VALUES ('pending',1,'pending','event',$1,$2)""",
                b"{}",
                b"{}",
            )
            task = asyncio.create_task(consumer.audit_verified_checkpoint([]))

            async def blocked():
                while not await admin.fetchval(
                    "SELECT cardinality(pg_blocking_pids($1)) > 0",
                    first.get_server_pid(),
                ):
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(blocked(), 5)
        with pytest.raises(EventStoreError, match="incomplete"):
            await task
        assert await publisher.publish_batch() == 1
        assert await consumer.audit_verified_checkpoint([]) == (0, 1)
        assert (
            await admin.fetchval(f'SELECT count(*) FROM "{args["checkpoint_table"]}"')
            == 0
        )


async def test_checkpoint_inspection_lifecycle_and_nonmutation():
    from quadkit.events.stores.postgres import PublicationCheckpointInspection

    async with fixture() as (admin, first, second, store, publisher, args, _):
        reader = FencedPublicationConsumer(first, **args)
        writer = FencedPublicationConsumer(second, **args)
        assert await reader.inspect_checkpoint("p") is None
        assert (
            await admin.fetchval(f'SELECT count(*) FROM "{args["checkpoint_table"]}"')
            == 0
        )
        await store.append("s", [DomainEvent()])
        await publisher.publish_batch()
        assert await writer.seed_verified_checkpoint("p", [1]) == 1
        seeded = await reader.inspect_checkpoint("p")
        assert type(seeded) is PublicationCheckpointInspection
        assert (
            seeded.consumer,
            seeded.feed_id,
            seeded.position,
            seeded.token,
            seeded.state,
        ) == ("p", args["feed_id"], 1, 0, "unowned")
        assert seeded.owner is None
        assert seeded.expires_at is None
        owner = uuid4()
        lease = await writer.claim("p", owner, duration=30)
        active = await reader.inspect_checkpoint("p")
        assert (active.state, active.owner, active.token, active.position) == (
            "owned",
            owner,
            lease.token,
            1,
        )
        assert active.expires_at > active.observed_at
        await admin.execute(
            f"UPDATE \"{args['checkpoint_table']}\" SET expires_at=clock_timestamp()-interval '1 second' WHERE name=$1",
            "p",
        )
        expired = await reader.inspect_checkpoint("p")
        assert expired.state == "expired"
        assert expired.owner == owner
        assert expired.expires_at <= expired.observed_at
        await writer.release(lease)
        unowned = await reader.inspect_checkpoint("p")
        assert (unowned.state, unowned.owner, unowned.token, unowned.position) == (
            "unowned",
            None,
            lease.token,
            1,
        )


async def test_checkpoint_inspection_sees_committed_not_uncommitted_state():
    async with fixture() as (admin, first, second, _, _, args, _):
        reader = FencedPublicationConsumer(first, **args)
        writer = FencedPublicationConsumer(second, **args)
        assert await writer.seed_verified_checkpoint("p", []) == 0
        tx = admin.transaction()
        await tx.start()
        try:
            await admin.execute(
                f'UPDATE "{args["checkpoint_table"]}" SET position=7 WHERE name=$1', "p"
            )
            # A plain read observes the previously committed row; it does not
            # wait for a competing checkpoint update or provide a fence.
            assert (
                await asyncio.wait_for(reader.inspect_checkpoint("p"), 2)
            ).position == 0
            await tx.commit()
            assert (await reader.inspect_checkpoint("p")).position == 7
        finally:
            if admin.is_in_transaction():
                await tx.rollback()


async def test_checkpoint_inspection_reconciles_lost_seed_reply():
    async with fixture() as (_, first, second, _, _, args, _):

        class LostCommit:
            def __getattr__(self, name):
                return getattr(first, name)

            @asynccontextmanager
            async def transaction(self, **kwargs):
                async with first.transaction(**kwargs):
                    yield
                raise OSError("private lost reply")

        with pytest.raises(EventStoreError, match="outcome unknown") as exc:
            await FencedPublicationConsumer(
                LostCommit(), **args
            ).seed_verified_checkpoint("p", [])
        assert "private" not in str(exc.value)
        found = await FencedPublicationConsumer(second, **args).inspect_checkpoint("p")
        assert (found.position, found.token, found.state) == (0, 0, "unowned")
        assert (
            await FencedPublicationConsumer(second, **args).inspect_checkpoint(
                "missing"
            )
            is None
        )


async def test_checkpoint_inspection_refuses_malformed_result_and_wrong_identity():
    async with fixture() as (_, first, second, _, _, args, _):
        await FencedPublicationConsumer(first, **args).seed_verified_checkpoint("p", [])

        class CorruptRow:
            def __getattr__(self, name):
                return getattr(second, name)

            async def fetchrow(self, sql, *params):
                row = await second.fetchrow(sql, *params)
                if sql.startswith("SELECT name, position, token"):
                    result = dict(row)
                    result["position"] = "private invalid value"
                    return result
                return row

        with pytest.raises(EventStoreError, match="Invalid fenced checkpoint") as exc:
            await FencedPublicationConsumer(CorruptRow(), **args).inspect_checkpoint(
                "p"
            )
        assert "private" not in str(exc.value)
        wrong = FencedPublicationConsumer(second, **{**args, "feed_id": uuid4()})
        with pytest.raises(EventStoreError):
            await wrong.inspect_checkpoint("p")
        with pytest.raises(ValueError, match="consumer name"):
            await FencedPublicationConsumer(first, **args).inspect_checkpoint("")


async def test_checkpoint_inspection_swallowed_cancel_replaces_connection():
    async with fixture() as (_, first, second, _, _, args, _):
        await FencedPublicationConsumer(first, **args).seed_verified_checkpoint("p", [])
        entered = asyncio.Event()

        class PausedRead:
            def __getattr__(self, name):
                return getattr(second, name)

            async def fetchrow(self, sql, *params):
                row = await second.fetchrow(sql, *params)
                if sql.startswith("SELECT name, position, token"):
                    entered.set()
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        return row
                return row

        consumer = FencedPublicationConsumer(PausedRead(), **args)
        running = asyncio.create_task(consumer.inspect_checkpoint("p"))
        await asyncio.wait_for(entered.wait(), 5)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        assert second.is_closed()
        with pytest.raises(EventStoreError, match="must be replaced"):
            await consumer.inspect_checkpoint("p")
        assert (
            await FencedPublicationConsumer(first, **args).inspect_checkpoint("p")
        ).position == 0


async def test_checkpoint_inspection_after_lost_processing_commit():
    async with fixture() as (admin, first, second, store, publisher, args, effects):
        await store.append("s", [DomainEvent()])
        await publisher.publish_batch()
        initial = FencedPublicationConsumer(first, **args)
        lease = await initial.claim("p", uuid4())

        class LostCommit:
            def __getattr__(self, name):
                return getattr(first, name)

            @asynccontextmanager
            async def transaction(self, **kwargs):
                async with first.transaction(**kwargs):
                    yield
                raise OSError("private lost reply")

        async def handler(connection, event):
            await connection.execute(
                f'INSERT INTO "{effects}" VALUES ($1)', event["publication_position"]
            )

        with pytest.raises(EventStoreError, match="outcome unknown"):
            await FencedPublicationConsumer(LostCommit(), **args).process_next(
                lease, 0, handler
            )
        observed = await FencedPublicationConsumer(second, **args).inspect_checkpoint(
            "p"
        )
        assert observed.state == "owned"
        assert observed.position == 1
        assert observed.token == lease.token
        assert await admin.fetchval(f'SELECT count(*) FROM "{effects}"') == 1


async def test_claim_existing_requires_seed_and_preserves_default_claim_behavior():
    async with fixture() as (_, first, second, store, publisher, args, _):
        a = FencedPublicationConsumer(first, **args)
        b = FencedPublicationConsumer(second, **args)
        with pytest.raises(EventStoreError, match="Missing fenced checkpoint"):
            await a.claim_existing("migrated", uuid4())
        assert await b.inspect_checkpoint("migrated") is None
        await store.append("s", [DomainEvent(), DomainEvent()])
        await publisher.publish_batch()
        assert await a.seed_verified_checkpoint("migrated", [1]) == 1
        first_lease, competitor = await asyncio.gather(
            a.claim_existing("migrated", uuid4()), b.claim_existing("migrated", uuid4())
        )
        assert sum(value is not None for value in (first_lease, competitor)) == 1
        lease = first_lease or competitor
        assert lease.position == 1
        assert lease.token == 1
        owner = a if first_lease is not None else b
        other = b if first_lease is not None else a
        await owner.release(lease)
        resumed = await other.claim_existing("migrated", uuid4())
        assert (resumed.position, resumed.token) == (1, 2)
        # Legacy opt-in creation behavior stays explicit and unchanged.
        created = await a.claim("fresh", uuid4())
        assert (created.position, created.token) == (0, 1)


async def test_claim_existing_does_not_create_while_insert_is_uncommitted():
    async with fixture() as (admin, first, _, _, _, args, _):
        tx = admin.transaction()
        await tx.start()
        consumer = FencedPublicationConsumer(first, **args)
        try:
            await admin.execute(
                f'INSERT INTO "{args["checkpoint_table"]}" (name,position,token) VALUES ($1,0,0)',
                "pending",
            )
            with pytest.raises(EventStoreError, match="Missing fenced checkpoint"):
                await asyncio.wait_for(consumer.claim_existing("pending", uuid4()), 2)
            await tx.commit()
            claimed = await consumer.claim_existing("pending", uuid4())
            assert (claimed.position, claimed.token) == (0, 1)
        finally:
            if admin.is_in_transaction():
                await tx.rollback()


async def test_claim_existing_lost_commit_requires_inspection():
    async with fixture() as (_, first, second, _, _, args, _):
        initial = FencedPublicationConsumer(first, **args)
        await initial.seed_verified_checkpoint("p", [])
        owner = uuid4()

        class LostCommit:
            def __getattr__(self, name):
                return getattr(first, name)

            @asynccontextmanager
            async def transaction(self, **kwargs):
                async with first.transaction(**kwargs):
                    yield
                raise OSError("private failure")

        with pytest.raises(EventStoreError, match="outcome unknown") as exc:
            await FencedPublicationConsumer(LostCommit(), **args).claim_existing(
                "p", owner
            )
        assert "private" not in str(exc.value)
        observer = FencedPublicationConsumer(second, **args)
        observed = await observer.inspect_checkpoint("p")
        assert (observed.state, observed.owner, observed.token, observed.position) == (
            "owned",
            owner,
            1,
            0,
        )
        assert await observer.claim_existing("p", uuid4()) is None


async def test_claim_existing_swallowed_cancellation_rolls_back_update():
    async with fixture() as (_, first, second, _, _, args, _):
        await FencedPublicationConsumer(second, **args).seed_verified_checkpoint(
            "p", []
        )
        entered = asyncio.Event()

        class PausedUpdate:
            def __getattr__(self, name):
                return getattr(first, name)

            async def fetchrow(self, sql, *params):
                row = await first.fetchrow(sql, *params)
                if sql.startswith("UPDATE") and "SET owner=$2" in sql:
                    entered.set()
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        return row
                return row

        worker = FencedPublicationConsumer(PausedUpdate(), **args)
        task = asyncio.create_task(worker.claim_existing("p", uuid4()))
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert first.is_closed()
        observed = await FencedPublicationConsumer(second, **args).inspect_checkpoint(
            "p"
        )
        assert (observed.state, observed.token, observed.position) == ("unowned", 0, 0)


async def test_claim_existing_expected_rejects_stale_and_competing_observations():
    async with fixture() as (admin, first, second, store, publisher, args, effects):
        await store.append("s", [DomainEvent(), DomainEvent()])
        await publisher.publish_batch()
        a, b = (
            FencedPublicationConsumer(first, **args),
            FencedPublicationConsumer(second, **args),
        )
        await a.seed_verified_checkpoint("p", [1])
        expected = await a.inspect_checkpoint("p")
        outcomes = await asyncio.gather(
            a.claim_existing("p", uuid4(), expected=expected),
            b.claim_existing("p", uuid4(), expected=expected),
            return_exceptions=True,
        )
        leases = [item for item in outcomes if not isinstance(item, Exception)]
        errors = [item for item in outcomes if isinstance(item, Exception)]
        assert len(leases) == len(errors) == 1
        assert isinstance(errors[0], EventStoreError)
        assert "changed since inspection" in str(errors[0])
        lease = leases[0]
        assert (lease.position, lease.token) == (1, 1)
        await a.release(lease)
        with pytest.raises(EventStoreError, match="changed since inspection"):
            await b.claim_existing("p", uuid4(), expected=expected)
        fresh = await b.inspect_checkpoint("p")
        next_lease = await b.claim_existing("p", uuid4(), expected=fresh)
        assert (next_lease.position, next_lease.token) == (1, 2)
        assert await admin.fetchval(f'SELECT count(*) FROM "{effects}"') == 0


async def test_claim_existing_expected_validates_and_rechecks_under_lock():
    from dataclasses import replace

    async with fixture() as (admin, first, second, _, _, args, _):
        reader = FencedPublicationConsumer(first, **args)
        await reader.seed_verified_checkpoint("p", [])
        expected = await reader.inspect_checkpoint("p")
        for invalid in (
            replace(expected, feed_id=uuid4()),
            replace(expected, consumer="other"),
            replace(expected, token=True),
            replace(expected, state="expired"),
        ):
            with pytest.raises(ValueError, match="Invalid checkpoint observation"):
                await reader.claim_existing("p", uuid4(), expected=invalid)
        assert (await reader.inspect_checkpoint("p")).token == 0
        tx = admin.transaction()
        await tx.start()
        try:
            await admin.fetchval(
                f'SELECT name FROM "{args["checkpoint_table"]}" WHERE name=$1 FOR UPDATE',
                "p",
            )
            waiting = asyncio.create_task(
                FencedPublicationConsumer(second, **args).claim_existing(
                    "p", uuid4(), expected=expected
                )
            )

            async def blocked():
                while not await admin.fetchval(
                    "SELECT cardinality(pg_blocking_pids($1)) > 0",
                    second.get_server_pid(),
                ):
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(blocked(), 5)
            await admin.execute(
                f'UPDATE "{args["checkpoint_table"]}" SET token=1 WHERE name=$1', "p"
            )
            await tx.commit()
            with pytest.raises(EventStoreError, match="changed since inspection"):
                await asyncio.wait_for(waiting, 5)
            assert (await reader.inspect_checkpoint("p")).state == "unowned"
        finally:
            if admin.is_in_transaction():
                await tx.rollback()


async def test_claim_existing_expected_allows_natural_expiry_but_not_renewal():
    async with fixture() as (_, first, second, _, _, args, _):
        a, b = (
            FencedPublicationConsumer(first, **args),
            FencedPublicationConsumer(second, **args),
        )
        await a.seed_verified_checkpoint("p", [])
        lease = await a.claim_existing("p", uuid4(), duration=0.25)
        before_renew = await b.inspect_checkpoint("p")
        await a.renew(lease, duration=1)
        with pytest.raises(EventStoreError, match="changed since inspection"):
            await b.claim_existing("p", uuid4(), expected=before_renew)
        renewed = await b.inspect_checkpoint("p")
        assert await b.claim_existing("p", uuid4(), expected=renewed) is None
        await asyncio.sleep(1.1)
        replacement = await b.claim_existing("p", uuid4(), expected=renewed)
        assert replacement.token == lease.token + 1


async def test_guarded_publisher_refuses_changed_feed_identity_before_publication():
    from quadkit.events.stores.postgres.guarded_publication import (
        GuardedPostgresEventPublisher,
    )

    async with fixture() as (admin, first, _, store, _, args, _):
        await store.append("s", [DomainEvent()])
        guarded = GuardedPostgresEventPublisher(first, **{**args, "feed_id": uuid4()})
        with pytest.raises(EventStoreError, match="identity"):
            await guarded.publish_batch()
        assert (
            await admin.fetchval(f'SELECT position FROM "{args["counter_table"]}"') == 0
        )
        assert await admin.fetchval(f'SELECT count(*) FROM "{args["feed_table"]}"') == 0


@pytest.mark.parametrize(
    "table",
    [
        "events_table",
        "feed_table",
        "counter_table",
        "checkpoint_table",
        "metadata_table",
    ],
)
@pytest.mark.parametrize("flag", ["ENABLE", "FORCE"])
async def test_guarded_publisher_refuses_row_security(table, flag):
    from quadkit.events.stores.postgres import GuardedPostgresEventPublisher

    async with fixture() as (admin, first, _, store, _, args, _):
        await store.append("s", [DomainEvent()])
        publisher = GuardedPostgresEventPublisher(first, **args)
        await admin.execute(f'ALTER TABLE "{args[table]}" {flag} ROW LEVEL SECURITY')
        with pytest.raises(EventStoreError, match="relations"):
            await publisher.publish_batch()
        assert (
            await admin.fetchval(f'SELECT position FROM "{args["counter_table"]}"') == 0
        )
        assert await admin.fetchval(f'SELECT count(*) FROM "{args["feed_table"]}"') == 0


@pytest.mark.parametrize("table", ["events_table", "feed_table", "counter_table"])
async def test_guarded_publisher_refuses_disabled_retention_trigger(table):
    from quadkit.events.stores.postgres import GuardedPostgresEventPublisher

    async with fixture() as (admin, first, _, store, _, args, _):
        await store.append("s", [DomainEvent()])
        publisher = GuardedPostgresEventPublisher(first, **args)
        await admin.execute(
            f'ALTER TABLE "{args[table]}" DISABLE TRIGGER quadkit_publication_retention'
        )
        with pytest.raises(EventStoreError, match="retention"):
            await publisher.publish_batch()
        assert await admin.fetchval(f'SELECT count(*) FROM "{args["feed_table"]}"') == 0
        await admin.execute(
            f'ALTER TABLE "{args[table]}" ENABLE TRIGGER quadkit_publication_retention'
        )
        assert await publisher.publish_batch() == 1


async def test_guarded_publisher_rechecks_rls_after_relation_lock_wait():
    from quadkit.events.stores.postgres import GuardedPostgresEventPublisher

    async with fixture() as (admin, first, _, store, _, args, _):
        await store.append("s", [DomainEvent()])
        publisher = GuardedPostgresEventPublisher(first, **args)
        task = None
        async with admin.transaction():
            await admin.execute(
                f'ALTER TABLE "{args["events_table"]}" ENABLE ROW LEVEL SECURITY'
            )
            task = asyncio.create_task(publisher.publish_batch())

            async def wait_for_lock():
                while not await admin.fetchval(
                    "SELECT cardinality(pg_blocking_pids($1)) > 0",
                    first.get_server_pid(),
                ):
                    await asyncio.sleep(0.01)

            try:
                await asyncio.wait_for(wait_for_lock(), 5)
            except BaseException:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                raise
        with pytest.raises(EventStoreError, match="relations"):
            await asyncio.wait_for(task, 5)
        assert await admin.fetchval(f'SELECT count(*) FROM "{args["feed_table"]}"') == 0


async def test_guarded_publishers_serialize_and_publish_late_source_commit():
    from quadkit.events.stores.postgres import GuardedPostgresEventPublisher

    async with fixture() as (admin, first, second, slow, reader, args, _):
        provider = PostgresProvider(os.environ["QUADKIT_TEST_POSTGRES_URL"])
        await provider.connect()
        fast = PostgresEventStore(
            PostgresEventStoreConfig(events_table=args["events_table"]), provider
        )
        a, b = (
            GuardedPostgresEventPublisher(first, **args),
            GuardedPostgresEventPublisher(second, **args),
        )
        try:
            async with slow.provider.transaction():
                await slow.append("slow", [DomainEvent()])
                await fast.append("fast", [DomainEvent(), DomainEvent()])
                counts = await asyncio.wait_for(
                    asyncio.gather(a.publish_batch(1), b.publish_batch(1)), 5
                )
                assert sorted(counts) == [1, 1]
                assert [r["source_sequence"] for r in await reader.read_batch()] == [
                    2,
                    3,
                ]
            assert await a.publish_batch() == 1
            assert [r["source_sequence"] for r in await reader.read_batch()] == [
                2,
                3,
                1,
            ]
            assert await b.publish_batch() == 0
            assert (
                await admin.fetchval(f'SELECT position FROM "{args["counter_table"]}"')
                == 3
            )
        finally:
            await provider.disconnect()


async def test_guarded_publisher_locks_retention_ddl_but_allows_normal_append():
    from quadkit.events.stores.postgres import GuardedPostgresEventPublisher

    async with fixture() as (admin, first, second, store, _, args, _):
        await store.append("before", [DomainEvent()])
        entered, release = asyncio.Event(), asyncio.Event()

        class PauseCounter:
            def __getattr__(self, name):
                return getattr(first, name)

            async def fetchval(self, sql, *params):
                if sql.startswith("SELECT position FROM") and "FOR UPDATE" in sql:
                    entered.set()
                    await release.wait()
                return await first.fetchval(sql, *params)

        publisher = GuardedPostgresEventPublisher(PauseCounter(), **args)
        task = asyncio.create_task(publisher.publish_batch())
        ddl = None
        try:
            await asyncio.wait_for(entered.wait(), 5)
            await asyncio.wait_for(store.append("during", [DomainEvent()]), 5)
            ddl = asyncio.create_task(
                second.execute(
                    f'ALTER TABLE "{args["events_table"]}" DISABLE TRIGGER quadkit_publication_retention'
                )
            )

            async def wait_for_lock():
                while not await admin.fetchval(
                    "SELECT cardinality(pg_blocking_pids($1)) > 0",
                    second.get_server_pid(),
                ):
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(wait_for_lock(), 5)
            assert not ddl.done()
            release.set()
            assert await asyncio.wait_for(task, 5) == 2
            await asyncio.wait_for(ddl, 5)
            with pytest.raises(EventStoreError, match="retention"):
                await publisher.publish_batch()
        finally:
            release.set()
            if ddl is not None:
                await asyncio.gather(task, ddl, return_exceptions=True)
            else:
                await asyncio.gather(task, return_exceptions=True)


async def test_guarded_publisher_lost_commit_reply_reconciles_without_duplicates():
    from quadkit.events.stores.postgres import GuardedPostgresEventPublisher

    async with fixture() as (admin, first, second, store, _, args, _):
        await store.append("s", [DomainEvent(), DomainEvent()])

        class LostCommit:
            def __getattr__(self, name):
                return getattr(first, name)

            @asynccontextmanager
            async def transaction(self, **kwargs):
                async with first.transaction(**kwargs):
                    yield
                raise OSError("private commit reply")

        with pytest.raises(EventStoreError, match="outcome unknown") as exc:
            await GuardedPostgresEventPublisher(LostCommit(), **args).publish_batch()
        assert "private" not in str(exc.value)
        assert await admin.fetchval(f'SELECT count(*) FROM "{args["feed_table"]}"') == 2
        assert await GuardedPostgresEventPublisher(second, **args).publish_batch() == 0
        assert (
            await admin.fetchval(f'SELECT position FROM "{args["counter_table"]}"') == 2
        )


async def test_guarded_publisher_swallowed_cancellation_rolls_back_and_invalidates():
    from quadkit.events.stores.postgres import GuardedPostgresEventPublisher

    async with fixture() as (admin, first, second, store, _, args, _):
        await store.append("s", [DomainEvent()])
        reached = asyncio.Event()

        class SwallowInsert:
            def __getattr__(self, name):
                return getattr(first, name)

            async def fetchval(self, sql, *params):
                result = await first.fetchval(sql, *params)
                if sql.startswith("WITH inserted AS"):
                    reached.set()
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        return result
                return result

        publisher = GuardedPostgresEventPublisher(SwallowInsert(), **args)
        task = asyncio.create_task(publisher.publish_batch())
        await asyncio.wait_for(reached.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert first.is_closed()
        assert await admin.fetchval(f'SELECT count(*) FROM "{args["feed_table"]}"') == 0
        with pytest.raises(EventStoreError, match="replace"):
            await publisher.publish_batch()
        assert await GuardedPostgresEventPublisher(second, **args).publish_batch() == 1


async def test_guarded_publisher_requires_extra_source_lock_privilege():
    from quadkit.events.stores.postgres import GuardedPostgresEventPublisher

    async with fixture() as (admin, first, _, store, _, args, _):
        await store.append("s", [DomainEvent()])
        role = "publisher_" + uuid4().hex
        await admin.execute(f'CREATE ROLE "{role}" NOLOGIN')
        try:
            for key in (
                "events_table",
                "feed_table",
                "counter_table",
                "checkpoint_table",
                "metadata_table",
            ):
                await admin.execute(f'GRANT SELECT ON "{args[key]}" TO "{role}"')
            await admin.execute(f'GRANT INSERT ON "{args["feed_table"]}" TO "{role}"')
            await admin.execute(
                f'GRANT UPDATE ON "{args["counter_table"]}" TO "{role}"'
            )
            await first.execute(f'SET ROLE "{role}"')
            publisher = GuardedPostgresEventPublisher(first, **args)
            with pytest.raises(EventStoreError, match="outcome unknown"):
                await publisher.publish_batch()
            assert (
                await admin.fetchval(f'SELECT count(*) FROM "{args["feed_table"]}"')
                == 0
            )
            # ROW EXCLUSIVE on the source needs a write privilege. This also
            # gives the role the ability to insert source rows and is not a
            # least-privilege solution by itself.
            await admin.execute(f'GRANT INSERT ON "{args["events_table"]}" TO "{role}"')
            assert await publisher.publish_batch() == 1
        finally:
            await first.execute("RESET ROLE")
            await admin.execute(f'DROP OWNED BY "{role}"')
            await admin.execute(f'DROP ROLE "{role}"')


async def test_guarded_publisher_cancel_after_commit_reports_unknown():
    from quadkit.events.stores.postgres import GuardedPostgresEventPublisher

    async with fixture() as (admin, first, second, store, _, args, _):
        await store.append("s", [DomainEvent()])
        committed = asyncio.Event()

        class SwallowAfterCommit:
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
                    pass

        publisher = GuardedPostgresEventPublisher(SwallowAfterCommit(), **args)
        task = asyncio.create_task(publisher.publish_batch())
        await asyncio.wait_for(committed.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert first.is_closed()
        assert await admin.fetchval(f'SELECT count(*) FROM "{args["feed_table"]}"') == 1
        with pytest.raises(EventStoreError, match="replace"):
            await publisher.publish_batch()
        assert await GuardedPostgresEventPublisher(second, **args).publish_batch() == 0


async def test_guarded_publisher_rejects_suppressed_feed_insert_without_counter_advance():
    from quadkit.events.stores.postgres import GuardedPostgresEventPublisher

    async with fixture() as (admin, first, _, store, _, args, _):
        await store.append("s", [DomainEvent()])
        function = "suppress_" + uuid4().hex
        feed = args["feed_table"]
        await admin.execute(
            f'CREATE FUNCTION "{function}"() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NULL; END $$'
        )
        try:
            await admin.execute(
                f'CREATE TRIGGER suppress_insert BEFORE INSERT ON "{feed}" FOR EACH ROW EXECUTE FUNCTION "{function}"()'
            )
            publisher = GuardedPostgresEventPublisher(first, **args)
            with pytest.raises(EventStoreError, match="acknowledgement"):
                await publisher.publish_batch()
            assert (
                await admin.fetchval(f'SELECT position FROM "{args["counter_table"]}"')
                == 0
            )
            assert await admin.fetchval(f'SELECT count(*) FROM "{feed}"') == 0
        finally:
            await admin.execute(f'DROP TRIGGER IF EXISTS suppress_insert ON "{feed}"')
            await admin.execute(f'DROP FUNCTION "{function}"()')


async def test_guarded_publication_read_and_audit_refuse_wrong_identity():
    from quadkit.events.stores.postgres import GuardedPostgresEventPublication

    async with fixture() as (_, first, _, store, publisher, args, _):
        await store.append("s", [DomainEvent()])
        assert await publisher.publish_batch() == 1
        guarded = GuardedPostgresEventPublication(first, **{**args, "feed_id": uuid4()})
        for call in (guarded.read_batch(), guarded.audit()):
            with pytest.raises(EventStoreError, match="identity"):
                await call


@pytest.mark.parametrize("operation", ["read", "audit"])
@pytest.mark.parametrize(
    "table",
    [
        "events_table",
        "feed_table",
        "counter_table",
        "checkpoint_table",
        "metadata_table",
    ],
)
async def test_guarded_publication_reads_refuse_rls(operation, table):
    from quadkit.events.stores.postgres import GuardedPostgresEventPublication

    async with fixture() as (admin, first, _, store, publisher, args, _):
        await store.append("s", [DomainEvent()])
        await publisher.publish_batch()
        guarded = GuardedPostgresEventPublication(first, **args)
        await admin.execute(f'ALTER TABLE "{args[table]}" ENABLE ROW LEVEL SECURITY')
        call = guarded.read_batch() if operation == "read" else guarded.audit()
        with pytest.raises(EventStoreError, match="relations"):
            await call


@pytest.mark.parametrize("operation", ["read", "audit"])
async def test_guarded_publication_reads_recheck_rls_after_wait(operation):
    from quadkit.events.stores.postgres import GuardedPostgresEventPublication

    async with fixture() as (admin, first, _, store, publisher, args, _):
        await store.append("s", [DomainEvent()])
        await publisher.publish_batch()
        guarded = GuardedPostgresEventPublication(first, **args)
        task = None
        async with admin.transaction():
            await admin.execute(
                f'ALTER TABLE "{args["events_table"]}" ENABLE ROW LEVEL SECURITY'
            )
            task = asyncio.create_task(
                guarded.read_batch() if operation == "read" else guarded.audit()
            )

            async def wait_for_lock():
                while not await admin.fetchval(
                    "SELECT cardinality(pg_blocking_pids($1)) > 0",
                    first.get_server_pid(),
                ):
                    await asyncio.sleep(0.01)

            try:
                await asyncio.wait_for(wait_for_lock(), 5)
            except BaseException:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                raise
        with pytest.raises(EventStoreError, match="relations"):
            await asyncio.wait_for(task, 5)


@pytest.mark.parametrize("operation", ["read", "audit"])
async def test_guarded_publication_reads_refuse_missing_retention(operation):
    from quadkit.events.stores.postgres import GuardedPostgresEventPublication

    async with fixture() as (admin, first, _, store, publisher, args, _):
        await store.append("s", [DomainEvent()])
        await publisher.publish_batch()
        guarded = GuardedPostgresEventPublication(first, **args)
        await admin.execute(
            f'ALTER TABLE "{args["feed_table"]}" DISABLE TRIGGER quadkit_publication_retention'
        )
        call = guarded.read_batch() if operation == "read" else guarded.audit()
        with pytest.raises(EventStoreError, match="retention"):
            await call


async def test_guarded_publication_page_counter_and_rows_share_snapshot():
    from quadkit.events.stores.postgres import GuardedPostgresEventPublication

    async with fixture() as (_, first, second, store, publisher, args, _):
        await store.append("s", [DomainEvent()])
        await publisher.publish_batch()
        reached, release = asyncio.Event(), asyncio.Event()

        class PauseAfterCounter:
            def __getattr__(self, name):
                return getattr(first, name)

            async def fetchval(self, sql, *params):
                result = await first.fetchval(sql, *params)
                if sql.startswith("SELECT position FROM") and "FOR UPDATE" not in sql:
                    reached.set()
                    await release.wait()
                return result

        reader = GuardedPostgresEventPublication(PauseAfterCounter(), **args)
        writer = GuardedPostgresEventPublication(second, **args)
        task = asyncio.create_task(reader.read_batch())
        try:
            await asyncio.wait_for(reached.wait(), 5)
            await store.append("s", [DomainEvent()])
            assert await writer.publish_batch() == 1
        finally:
            release.set()
            rows = await asyncio.wait_for(task, 5)
        assert [row["publication_position"] for row in rows] == [1]
        assert [row["publication_position"] for row in await reader.read_batch()] == [
            1,
            2,
        ]
        report = await reader.audit()
        assert (report.source_count, report.published_count, report.pending_count) == (
            2,
            2,
            0,
        )


async def test_guarded_publication_works_with_typed_adapter_but_retains_cursor_guard():
    from quadkit.events.stores.postgres import GuardedPostgresEventPublication
    from quadkit.events.stores.postgres.published_store import (
        PostgresPublishedEventStore,
    )
    from quadkit.events.streaming.subscriber import EventSubscriber

    async with fixture() as (_, first, _, source, _, args, _):
        event = DomainEvent()
        await source.append("stream", [event])
        publication = GuardedPostgresEventPublication(first, **args)
        assert await publication.publish_batch() == 1
        typed = PostgresPublishedEventStore(source, publication)
        assert typed.sequence_cursor_commit_ordered is False
        with pytest.raises(EventStoreError, match="cursor can skip"):
            await EventSubscriber(event_store=typed).subscribe(
                "projection", lambda _: None
            )
        page = [item async for item in typed.stream_all()]
        assert len(page) == 1
        assert page[0].event_id == event.event_id
        assert page[0].sequence_number == 1
        assert page[0].stream_id == "stream"


async def test_guarded_publication_audit_remains_on_guard_snapshot():
    from quadkit.events.stores.postgres import GuardedPostgresEventPublication

    async with fixture() as (_, first, second, store, publisher, args, _):
        await store.append("s", [DomainEvent()])
        await publisher.publish_batch()
        entered, release = asyncio.Event(), asyncio.Event()

        class PauseAudit:
            def __getattr__(self, name):
                return getattr(first, name)

            async def fetchrow(self, sql, *params):
                if sql.startswith("SELECT (SELECT position FROM"):
                    entered.set()
                    await release.wait()
                return await first.fetchrow(sql, *params)

        reader = GuardedPostgresEventPublication(PauseAudit(), **args)
        writer = GuardedPostgresEventPublication(second, **args)
        task = asyncio.create_task(reader.audit())
        try:
            await asyncio.wait_for(entered.wait(), 5)
            await store.append("s", [DomainEvent()])
            await writer.publish_batch()
        finally:
            release.set()
            report = await asyncio.wait_for(task, 5)
        assert (report.source_count, report.published_count, report.last_position) == (
            1,
            1,
            1,
        )
        assert (await reader.audit()).published_count == 2


@pytest.mark.parametrize("operation", ["read", "audit"])
async def test_guarded_publication_read_swallowed_cancellation_invalidates_all_operations(
    operation,
):
    from quadkit.events.stores.postgres import GuardedPostgresEventPublication

    async with fixture() as (_, first, _, source, publisher, args, _):
        await source.append("s", [DomainEvent()])
        await publisher.publish_batch()
        reached = asyncio.Event()

        class SwallowRead:
            def __getattr__(self, name):
                return getattr(first, name)

            async def fetch(self, sql, *params):
                result = await first.fetch(sql, *params)
                if sql.startswith("SELECT f.position AS"):
                    reached.set()
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        return result
                return result

            async def fetchrow(self, sql, *params):
                result = await first.fetchrow(sql, *params)
                if sql.startswith("SELECT (SELECT position FROM"):
                    reached.set()
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        return result
                return result

        guarded = GuardedPostgresEventPublication(SwallowRead(), **args)
        task = asyncio.create_task(
            guarded.read_batch() if operation == "read" else guarded.audit()
        )
        await asyncio.wait_for(reached.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert first.is_closed()
        for call in (guarded.publish_batch(), guarded.read_batch(), guarded.audit()):
            with pytest.raises(EventStoreError, match="replace"):
                await call


@pytest.mark.parametrize("operation", ["read", "audit"])
async def test_guarded_publication_does_not_return_results_after_failed_transaction_exit(
    operation,
):
    from quadkit.events.stores.postgres import GuardedPostgresEventPublication

    async with fixture() as (_, first, _, source, publisher, args, _):
        await source.append("s", [DomainEvent()])
        await publisher.publish_batch()

        class LostExit:
            def __getattr__(self, name):
                return getattr(first, name)

            @asynccontextmanager
            async def transaction(self, **kwargs):
                async with first.transaction(**kwargs):
                    yield
                raise OSError("private transaction exit")

        guarded = GuardedPostgresEventPublication(LostExit(), **args)
        call = guarded.read_batch() if operation == "read" else guarded.audit()
        with pytest.raises(EventStoreError, match="outcome unknown") as exc:
            await call
        assert "private" not in str(exc.value)


async def test_guarded_publication_and_fenced_consumer_process_late_commit_and_resume():
    from quadkit.events.stores.postgres import GuardedPostgresEventPublication

    async with fixture() as (admin, first, second, slow, _, args, effects):
        provider = PostgresProvider(os.environ["QUADKIT_TEST_POSTGRES_URL"])
        await provider.connect()
        fast = PostgresEventStore(
            PostgresEventStoreConfig(events_table=args["events_table"]), provider
        )
        publication = GuardedPostgresEventPublication(first, **args)
        consumer = FencedPublicationConsumer(second, **args)
        received = []

        async def handler(conn, event):
            received.append(event["source_sequence"])
            await conn.execute(
                f'INSERT INTO "{effects}" VALUES ($1)', event["publication_position"]
            )

        try:
            async with slow.provider.transaction():
                await slow.append("slow", [DomainEvent()])
                await fast.append("fast", [DomainEvent()])
                assert await publication.publish_batch() == 1
                assert [
                    row["source_sequence"] for row in await publication.read_batch()
                ] == [2]
                lease = await consumer.claim("projection", uuid4(), duration=30)
                assert lease is not None
                assert await consumer.process_next(lease, 0, handler) == 1
            assert await publication.publish_batch() == 1
            assert await consumer.process_next(lease, 1, handler) == 2
            assert received == [2, 1]
            await consumer.release(lease)
            resumed = FencedPublicationConsumer(second, **args)
            new_lease = await resumed.claim_existing("projection", uuid4(), duration=30)
            assert new_lease is not None
            assert new_lease.position == 2
            assert await resumed.process_next(new_lease, 2, handler) is None
            assert await admin.fetchval(f'SELECT count(*) FROM "{effects}"') == 2
        finally:
            await provider.disconnect()


async def test_guarded_publication_read_detects_retained_feed_gap_and_ahead_cursor():
    from quadkit.events.stores.postgres import GuardedPostgresEventPublication

    async with fixture() as (admin, first, _, source, publisher, args, _):
        await source.append("s", [DomainEvent(), DomainEvent()])
        await publisher.publish_batch()
        guarded = GuardedPostgresEventPublication(first, **args)
        assert await guarded.read_batch(2) == []
        with pytest.raises(EventStoreError, match="ahead"):
            await guarded.read_batch(3)
        feed = args["feed_table"]
        await admin.execute(
            f'ALTER TABLE "{feed}" DISABLE TRIGGER quadkit_publication_retention'
        )
        await admin.execute(f'DELETE FROM "{feed}" WHERE position=2')
        await admin.execute(
            f'ALTER TABLE "{feed}" ENABLE TRIGGER quadkit_publication_retention'
        )
        with pytest.raises(
            EventStoreError, match="Invalid PostgreSQL publication page"
        ):
            await guarded.read_batch()
        with pytest.raises(EventStoreError, match="Inconsistent"):
            await guarded.audit()


async def test_publication_worker_publishes_processes_and_releases_on_stop():
    from quadkit.events.stores.postgres import (
        FencedPublicationWorker,
        GuardedPostgresEventPublisher,
    )

    async with fixture() as (admin, first, second, source, _, args, effects):
        await source.append("s", [DomainEvent(), DomainEvent()])
        stop = asyncio.Event()
        seen = []

        async def handler(conn, event):
            seen.append(event["publication_position"])
            await conn.execute(
                f'INSERT INTO "{effects}" VALUES ($1)', event["publication_position"]
            )
            if len(seen) == 2:
                stop.set()

        consumer = FencedPublicationConsumer(second, **args)
        publisher = GuardedPostgresEventPublisher(first, **args)
        worker = FencedPublicationWorker(
            publisher, consumer, "projection", uuid4(), handler, create_if_missing=True
        )
        report = await asyncio.wait_for(worker.run(stop), 10)
        assert seen == [1, 2]
        assert (report.published, report.processed, report.position) == (2, 2, 2)
        snapshot = await consumer.inspect_checkpoint("projection")
        assert snapshot.state == "unowned"
        assert snapshot.position == 2
        assert await admin.fetchval(f'SELECT count(*) FROM "{effects}"') == 2


async def test_publication_worker_requires_matching_dedicated_connections_and_valid_options():
    from quadkit.events.stores.postgres import (
        FencedPublicationWorker,
        GuardedPostgresEventPublisher,
    )

    async with fixture() as (_, first, second, _, _, args, _):
        publisher = GuardedPostgresEventPublisher(first, **args)
        consumer = FencedPublicationConsumer(second, **args)

        async def handler(conn, event):
            pass

        def make(**options):
            return FencedPublicationWorker(
                publisher, consumer, "p", uuid4(), handler, **options
            )

        with pytest.raises(ValueError, match="separate connections"):
            FencedPublicationWorker(
                publisher,
                FencedPublicationConsumer(first, **args),
                "p",
                uuid4(),
                handler,
            )
        with pytest.raises(ValueError, match="identities must match"):
            FencedPublicationWorker(
                publisher,
                FencedPublicationConsumer(second, **{**args, "feed_id": uuid4()}),
                "p",
                uuid4(),
                handler,
            )
        for options in (
            {"create_if_missing": 1},
            {"poll_interval": 0},
            {"poll_interval": float("nan")},
            {"poll_interval": 11, "lease_seconds": 30},
            {"batch_size": True},
            {"batch_size": 10001},
            {"max_events_per_cycle": 0},
            {"max_events_per_cycle": 10001},
        ):
            with pytest.raises(ValueError, match=r"."):
                make(**options)
        stop = asyncio.Event()
        stop.set()
        worker = make()
        assert (await worker.run(stop)).position is None
        with pytest.raises(EventStoreError, match="only be run once"):
            await worker.run(stop)


async def test_publication_worker_existing_only_missing_checkpoint_fails_closed():
    from quadkit.events.stores.postgres import (
        FencedPublicationWorker,
        GuardedPostgresEventPublisher,
    )

    async with fixture() as (admin, first, second, source, _, args, _):
        await source.append("s", [DomainEvent()])

        async def handler(conn, event):
            raise AssertionError("must not process")

        worker = FencedPublicationWorker(
            GuardedPostgresEventPublisher(first, **args),
            FencedPublicationConsumer(second, **args),
            "p",
            uuid4(),
            handler,
        )
        with pytest.raises(EventStoreError, match="checkpoint"):
            await worker.run(asyncio.Event())
        assert await admin.fetchval(f'SELECT count(*) FROM "{args["feed_table"]}"') == 0
        assert (
            await admin.fetchval(f'SELECT count(*) FROM "{args["checkpoint_table"]}"')
            == 0
        )


async def test_publication_worker_contention_then_resume_existing_checkpoint():
    from quadkit.events.stores.postgres import (
        FencedPublicationWorker,
        GuardedPostgresEventPublisher,
    )

    async with fixture() as (admin, first, second, source, _, args, effects):
        await source.append("s", [DomainEvent()])
        holder = FencedPublicationConsumer(admin, **args)
        lease = await holder.claim("p", uuid4(), 30)
        assert lease is not None
        stop = asyncio.Event()

        async def handler(conn, event):
            await conn.execute(f'INSERT INTO "{effects}" VALUES (1)')
            stop.set()

        worker = FencedPublicationWorker(
            GuardedPostgresEventPublisher(first, **args),
            FencedPublicationConsumer(second, **args),
            "p",
            uuid4(),
            handler,
            poll_interval=0.01,
        )
        task = asyncio.create_task(worker.run(stop))
        try:
            await asyncio.sleep(0.1)
            assert not task.done()
            assert (
                await admin.fetchval(f'SELECT count(*) FROM "{args["feed_table"]}"')
                == 0
            )
            await holder.release(lease)
            report = await asyncio.wait_for(task, 5)
            assert (report.published, report.processed, report.position) == (1, 1, 1)
            assert (await holder.inspect_checkpoint("p")).state == "unowned"
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("mode", ["error", "expiry", "cancel"])
async def test_publication_worker_handler_failure_rolls_back_and_leaves_lease(mode):
    from quadkit.events.stores.postgres import (
        FencedPublicationWorker,
        GuardedPostgresEventPublisher,
    )

    async with fixture() as (admin, first, second, source, _, args, effects):
        await source.append("s", [DomainEvent()])
        entered = asyncio.Event()

        async def handler(conn, event):
            await conn.execute(f'INSERT INTO "{effects}" VALUES (1)')
            entered.set()
            if mode == "error":
                raise ValueError("private details")
            if mode == "expiry":
                await conn.execute("SELECT pg_sleep(0.2)")
            else:
                await asyncio.Event().wait()

        observer = FencedPublicationConsumer(admin, **args)
        worker = FencedPublicationWorker(
            GuardedPostgresEventPublisher(first, **args),
            FencedPublicationConsumer(second, **args),
            "p",
            uuid4(),
            handler,
            create_if_missing=True,
            lease_seconds=0.1,
            poll_interval=0.01,
        )
        task = asyncio.create_task(worker.run(asyncio.Event()))
        await asyncio.wait_for(entered.wait(), 5)
        if mode == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert second.is_closed()
        else:
            with pytest.raises(EventStoreError) as exc:
                await task
            assert "private details" not in str(exc.value)
        assert await admin.fetchval(f'SELECT count(*) FROM "{effects}"') == 0
        snapshot = await observer.inspect_checkpoint("p")
        assert snapshot.position == 0
        assert snapshot.owner is not None
        # Explicitly expire the old lease to test reconciliation and restart.
        await admin.execute(
            f"UPDATE \"{args['checkpoint_table']}\" SET expires_at=clock_timestamp()-interval '1 second' WHERE name=$1",
            "p",
        )
        restart_conn = await asyncpg.connect(os.environ["QUADKIT_TEST_POSTGRES_URL"])
        try:
            stop = asyncio.Event()

            async def succeeds(conn, event):
                await conn.execute(f'INSERT INTO "{effects}" VALUES (1)')
                stop.set()

            restarted = FencedPublicationWorker(
                GuardedPostgresEventPublisher(first, **args),
                FencedPublicationConsumer(restart_conn, **args),
                "p",
                uuid4(),
                succeeds,
                poll_interval=0.01,
            )
            report = await asyncio.wait_for(restarted.run(stop), 5)
            assert (report.published, report.processed, report.position) == (0, 1, 1)
            assert await admin.fetchval(f'SELECT count(*) FROM "{effects}"') == 1
        finally:
            await restart_conn.close()


@pytest.mark.parametrize("lost", ["publish", "process", "release"])
async def test_publication_worker_committed_but_lost_reply_needs_reconciliation(lost):
    from quadkit.events.stores.postgres import (
        FencedPublicationWorker,
        GuardedPostgresEventPublisher,
    )

    async with fixture() as (admin, first, second, source, _, args, effects):
        await source.append("s", [DomainEvent()])

        class LostPublisher(GuardedPostgresEventPublisher):
            async def publish_batch(self, limit=100):
                result = await super().publish_batch(limit)
                if lost == "publish":
                    raise EventStoreError("simulated lost publish reply")
                return result

        class LostConsumer(FencedPublicationConsumer):
            async def process_next(self, lease, expected_position, handler):
                result = await super().process_next(lease, expected_position, handler)
                if lost == "process" and result is not None:
                    raise EventStoreError("simulated lost process reply")
                return result

            async def release(self, lease):
                await super().release(lease)
                if lost == "release":
                    raise EventStoreError("simulated lost release reply")

        stop = asyncio.Event()

        async def handler(conn, event):
            await conn.execute(f'INSERT INTO "{effects}" VALUES (1)')
            stop.set()

        worker = FencedPublicationWorker(
            LostPublisher(first, **args),
            LostConsumer(second, **args),
            "p",
            uuid4(),
            handler,
            create_if_missing=True,
            poll_interval=0.01,
        )
        with pytest.raises(EventStoreError, match="simulated lost"):
            await asyncio.wait_for(worker.run(stop), 5)
        observer = FencedPublicationConsumer(admin, **args)
        snapshot = await observer.inspect_checkpoint("p")
        assert await admin.fetchval(f'SELECT count(*) FROM "{args["feed_table"]}"') == 1
        assert snapshot.position == (0 if lost == "publish" else 1)
        assert await admin.fetchval(f'SELECT count(*) FROM "{effects}"') == (
            0 if lost == "publish" else 1
        )
        assert snapshot.state == ("unowned" if lost == "release" else "owned")


async def test_publication_worker_bounded_batches_and_stop_during_handler():
    from quadkit.events.stores.postgres import (
        FencedPublicationWorker,
        GuardedPostgresEventPublisher,
    )

    async with fixture() as (admin, first, second, source, _, args, effects):
        await source.append("s", [DomainEvent() for _ in range(5)])
        stop, entered, resume = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def handler(conn, event):
            await conn.execute(
                f'INSERT INTO "{effects}" VALUES ($1)', event["publication_position"]
            )
            if event["publication_position"] == 3:
                entered.set()
                await resume.wait()

        worker = FencedPublicationWorker(
            GuardedPostgresEventPublisher(first, **args),
            FencedPublicationConsumer(second, **args),
            "p",
            uuid4(),
            handler,
            create_if_missing=True,
            poll_interval=0.01,
            batch_size=2,
            max_events_per_cycle=1,
        )
        task = asyncio.create_task(worker.run(stop))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            stop.set()
            assert not task.done()
            resume.set()
            report = await asyncio.wait_for(task, 5)
            assert (report.published, report.processed, report.position) == (5, 3, 3)
            assert (
                await FencedPublicationConsumer(admin, **args).inspect_checkpoint("p")
            ).state == "unowned"
            assert await admin.fetchval(f'SELECT count(*) FROM "{effects}"') == 3

            async def remaining(conn, event):
                await conn.execute(
                    f'INSERT INTO "{effects}" VALUES ($1)',
                    event["publication_position"],
                )
                if event["publication_position"] == 5:
                    stop2.set()

            stop2 = asyncio.Event()
            restart = FencedPublicationWorker(
                GuardedPostgresEventPublisher(first, **args),
                FencedPublicationConsumer(second, **args),
                "p",
                uuid4(),
                remaining,
                poll_interval=0.01,
            )
            report2 = await asyncio.wait_for(restart.run(stop2), 5)
            assert (report2.published, report2.processed, report2.position) == (0, 2, 5)
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


async def test_publication_worker_stop_and_cancel_while_contended():
    from quadkit.events.stores.postgres import (
        FencedPublicationWorker,
        GuardedPostgresEventPublisher,
    )

    async with fixture() as (admin, first, second, _, _, args, _):
        holder = FencedPublicationConsumer(admin, **args)
        lease = await holder.claim("p", uuid4())
        assert lease is not None

        async def handler(conn, event):
            raise AssertionError("must not process")

        def make():
            return FencedPublicationWorker(
                GuardedPostgresEventPublisher(first, **args),
                FencedPublicationConsumer(second, **args),
                "p",
                uuid4(),
                handler,
                poll_interval=0.02,
            )

        stop = asyncio.Event()
        task = asyncio.create_task(make().run(stop))
        await asyncio.sleep(0.1)
        stop.set()
        report = await asyncio.wait_for(task, 5)
        assert (report.published, report.processed, report.position) == (0, 0, None)
        assert (await holder.inspect_checkpoint("p")).owner == lease.owner
        task = asyncio.create_task(make().run(asyncio.Event()))
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert (await holder.inspect_checkpoint("p")).owner == lease.owner
        await holder.release(lease)


@pytest.mark.parametrize("lost", ["claim", "publish", "process", "release"])
async def test_publication_worker_transaction_exit_lost_after_commit(lost):
    from quadkit.events.stores.postgres import (
        FencedPublicationWorker,
        GuardedPostgresEventPublisher,
    )

    async with fixture() as (admin, first, second, source, _, args, effects):
        await source.append("s", [DomainEvent()])

        class LostCommit:
            def __init__(self, conn, nth):
                self.conn = conn
                self.nth = nth
                self.count = 0

            def __getattr__(self, name):
                return getattr(self.conn, name)

            @asynccontextmanager
            async def transaction(self, **kwargs):
                self.count += 1
                number = self.count
                async with self.conn.transaction(**kwargs):
                    yield
                if number == self.nth:
                    raise OSError("sensitive lost reply")

        publisher_conn = LostCommit(first, 1 if lost == "publish" else -1)
        consumer_conn = LostCommit(
            second, {"claim": 1, "process": 4, "release": 5}.get(lost, -1)
        )
        stop = asyncio.Event()

        async def handler(conn, event):
            await conn.execute(f'INSERT INTO "{effects}" VALUES (1)')
            stop.set()

        worker = FencedPublicationWorker(
            GuardedPostgresEventPublisher(publisher_conn, **args),
            FencedPublicationConsumer(consumer_conn, **args),
            "p",
            uuid4(),
            handler,
            create_if_missing=True,
            poll_interval=0.01,
        )
        with pytest.raises(EventStoreError, match="outcome unknown") as exc:
            await asyncio.wait_for(worker.run(stop), 5)
        assert "sensitive" not in str(exc.value)
        snapshot = await FencedPublicationConsumer(admin, **args).inspect_checkpoint(
            "p"
        )
        assert snapshot.position == (1 if lost in ("process", "release") else 0)
        assert snapshot.state == ("unowned" if lost == "release" else "owned")
        assert await admin.fetchval(f'SELECT count(*) FROM "{effects}"') == (
            1 if lost in ("process", "release") else 0
        )
        assert await admin.fetchval(f'SELECT count(*) FROM "{args["feed_table"]}"') == (
            0 if lost == "claim" else 1
        )
