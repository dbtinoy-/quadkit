"""Fresh publication provisioning and retention with a real PostgreSQL."""

from __future__ import annotations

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
from quadkit.sql.exceptions import QueryError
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
async def fixture(*, definition=None):
    url = os.environ["QUADKIT_TEST_POSTGRES_URL"]
    suffix = uuid4().hex
    event, feed, counter = f"evt_{suffix}", f"feed_{suffix}", f"ctr_{suffix}"
    connection, admin = await asyncpg.connect(url), await asyncpg.connect(url)
    provider = PostgresProvider(url)
    await provider.connect()
    try:
        if definition is None:
            definition = (
                "global_sequence BIGSERIAL PRIMARY KEY, stream_id TEXT NOT NULL, "
                "stream_version INTEGER NOT NULL, event_id TEXT NOT NULL, event_type TEXT NOT NULL, "
                "event_data BYTEA NOT NULL, metadata BYTEA NOT NULL, timestamp TIMESTAMPTZ, "
                "UNIQUE (stream_id, stream_version)"
            )
        await admin.execute(f'CREATE TABLE "{event}" ({definition})')
        args = {"events_table": event, "feed_table": feed, "counter_table": counter}
        yield connection, admin, provider, args
    finally:
        if not connection.is_closed():
            await connection.close()
        await provider.disconnect()
        await admin.execute(f'DROP TABLE IF EXISTS "{feed}"')
        await admin.execute(f'DROP TABLE IF EXISTS "{counter}"')
        await admin.execute(f'DROP TABLE IF EXISTS "{event}"')
        digest = sha256(f"public:{event}".encode()).hexdigest()[:24]
        await admin.execute(f'DROP FUNCTION IF EXISTS "quadkit_pub_guard_{digest}"()')
        await admin.close()


async def test_install_enforces_source_and_feed_retention():
    async with fixture() as (conn, admin, provider, args):
        store = PostgresEventStore(
            PostgresEventStoreConfig(events_table=args["events_table"]), provider
        )
        await store.append("before", [DomainEvent()])
        info = await install_publication_schema(conn, **args)
        assert info.schema == "public"
        assert info.source_table == args["events_table"]
        assert info.feed_table == args["feed_table"]
        assert info.counter_table == args["counter_table"]
        assert (await PostgresEventPublication(conn, **args).audit()).pending_count == 1
        for sql in (
            f'UPDATE "{args["events_table"]}" SET stream_id = stream_id',
            f'DELETE FROM "{args["events_table"]}"',
            f'TRUNCATE "{args["events_table"]}" CASCADE',
            f'UPDATE "{args["feed_table"]}" SET position = position',
            f'DELETE FROM "{args["feed_table"]}"',
            f'TRUNCATE "{args["feed_table"]}"',
            f'DELETE FROM "{args["counter_table"]}"',
            f'TRUNCATE "{args["counter_table"]}"',
        ):
            with pytest.raises(asyncpg.RaiseError, match="history is immutable"):
                await admin.execute(sql)
        # Unpublished rows are protected too; writes and publishing still work.
        await store.append("after", [DomainEvent()])
        publication = PostgresEventPublication(conn, **args)
        assert await publication.publish_batch() == 2
        assert (await publication.audit()).pending_count == 0
        assert [row["stream_id"] for row in await publication.read_batch()] == [
            "before",
            "after",
        ]
        with pytest.raises(QueryError, match="history is immutable"):
            await store.compact("before", 1)


async def test_object_collision_rolls_back_without_modifying_existing_data():
    async with fixture() as (conn, admin, _, args):
        await admin.execute(f'CREATE TABLE "{args["feed_table"]}" (private TEXT)')
        with pytest.raises(
            EventStoreError, match="installation failed; outcome unknown"
        ):
            await install_publication_schema(conn, **args)
        assert (
            await admin.fetchval("SELECT to_regclass($1)", args["counter_table"])
            is None
        )
        assert (
            await admin.fetchval(
                "SELECT count(*) FROM pg_trigger WHERE tgrelid=$1::regclass AND NOT tgisinternal",
                args["events_table"],
            )
            == 0
        )
        assert (
            await admin.fetchval(
                "SELECT count(*) FROM information_schema.columns WHERE table_name=$1 AND column_name='private'",
                args["feed_table"],
            )
            == 1
        )


@pytest.mark.parametrize(
    "definition",
    [
        "global_sequence BIGSERIAL PRIMARY KEY, stream_id TEXT NOT NULL, stream_version INTEGER NOT NULL, event_id TEXT NOT NULL, event_type TEXT NOT NULL, event_data BYTEA NOT NULL, metadata BYTEA NOT NULL, timestamp TIMESTAMPTZ",
        "global_sequence BIGSERIAL PRIMARY KEY, stream_id TEXT NOT NULL, stream_version INTEGER NOT NULL, event_id TEXT NOT NULL, event_type TEXT NOT NULL, event_data BYTEA NOT NULL, timestamp TIMESTAMPTZ, UNIQUE(stream_id, stream_version)",
    ],
)
async def test_incompatible_source_fails_before_install(definition):
    async with fixture(definition=definition) as (conn, admin, _, args):
        with pytest.raises(EventStoreError, match="source"):
            await install_publication_schema(conn, **args)
        assert (
            await admin.fetchval("SELECT to_regclass($1)", args["feed_table"]) is None
        )
        assert (
            await admin.fetchval("SELECT to_regclass($1)", args["counter_table"])
            is None
        )


async def test_install_waits_for_writer_then_guards_retained_history():
    async with fixture() as (conn, admin, provider, args):
        store = PostgresEventStore(
            PostgresEventStoreConfig(events_table=args["events_table"]), provider
        )
        task = None
        async with provider.transaction():
            await store.append("slow", [DomainEvent()])
            task = asyncio.create_task(install_publication_schema(conn, **args))

            async def wait_for_block():
                while not await admin.fetchval(
                    "SELECT cardinality(pg_blocking_pids($1::int)) > 0",
                    conn.get_server_pid(),
                ):
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(wait_for_block(), 5)
            assert not task.done()
        await asyncio.wait_for(task, 5)
        publisher = PostgresEventPublication(conn, **args)
        assert await publisher.publish_batch() == 1
        assert (await publisher.read_batch())[0]["stream_id"] == "slow"


async def test_cancelled_install_releases_lock_and_does_not_leave_partial_schema():
    async with fixture() as (conn, admin, provider, args):
        store = PostgresEventStore(
            PostgresEventStoreConfig(events_table=args["events_table"]), provider
        )
        async with provider.transaction():
            await store.append("slow", [DomainEvent()])
            task = asyncio.create_task(install_publication_schema(conn, **args))

            async def wait_for_block():
                while not await admin.fetchval(
                    "SELECT cardinality(pg_blocking_pids($1::int)) > 0",
                    conn.get_server_pid(),
                ):
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(wait_for_block(), 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert conn.is_closed()
        assert (
            await admin.fetchval("SELECT to_regclass($1)", args["feed_table"]) is None
        )
        assert (
            await admin.fetchval("SELECT to_regclass($1)", args["counter_table"])
            is None
        )
        await install_publication_schema(admin, **args)


async def test_existing_transaction_is_rejected_before_ddl():
    async with fixture() as (conn, admin, _, args):
        async with conn.transaction():
            with pytest.raises(EventStoreError, match="dedicated idle"):
                await install_publication_schema(conn, **args)
        assert (
            await admin.fetchval("SELECT to_regclass($1)", args["feed_table"]) is None
        )


async def test_schema_change_while_installer_waits_is_rechecked():
    async with fixture() as (conn, admin, _, args):
        async with admin.transaction():
            await admin.execute(
                f'ALTER TABLE "{args["events_table"]}" ENABLE ROW LEVEL SECURITY'
            )
            task = asyncio.create_task(install_publication_schema(conn, **args))

            async def wait_for_block():
                while not await admin.fetchval(
                    "SELECT cardinality(pg_blocking_pids($1::int)) > 0",
                    conn.get_server_pid(),
                ):
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(wait_for_block(), 5)
        with pytest.raises(EventStoreError, match="source relation changed"):
            await asyncio.wait_for(task, 5)
        assert (
            await admin.fetchval("SELECT to_regclass($1)", args["feed_table"]) is None
        )


async def test_lost_commit_acknowledgement_requires_operator_reconciliation():
    async with fixture() as (conn, admin, _, args):

        class LostCommit:
            def __getattr__(self, name):
                return getattr(conn, name)

            @asynccontextmanager
            async def transaction(self, **kwargs):
                async with conn.transaction(**kwargs):
                    yield
                raise OSError("private lost reply")

        with pytest.raises(EventStoreError, match="outcome unknown") as exc:
            await install_publication_schema(LostCommit(), **args)
        assert "private" not in str(exc.value)
        assert (
            await admin.fetchval("SELECT to_regclass($1)", args["feed_table"])
            is not None
        )
        assert (
            await PostgresEventPublication(admin, **args).audit()
        ).last_position == 0
        with pytest.raises(EventStoreError, match="outcome unknown"):
            await install_publication_schema(admin, **args)


async def test_table_owner_can_disable_retention_guard():
    async with fixture() as (conn, admin, provider, args):
        store = PostgresEventStore(
            PostgresEventStoreConfig(events_table=args["events_table"]), provider
        )
        await store.append("s", [DomainEvent()])
        installed = await install_publication_schema(conn, **args)
        await admin.execute(
            f'ALTER TABLE "{args["events_table"]}" DISABLE TRIGGER "{installed.trigger}"'
        )
        # Owners and superusers must be governed separately; this demonstrates
        # the guard is not a security boundary against privileged administrators.
        assert (
            await admin.execute(f'DELETE FROM "{args["events_table"]}"') == "DELETE 1"
        )
        assert (await PostgresEventPublication(conn, **args).audit()).source_count == 0


async def test_non_owner_role_cannot_disable_trigger_and_can_publish_when_granted():
    async with fixture() as (conn, admin, provider, args):
        if not await admin.fetchval(
            "SELECT rolsuper OR rolcreaterole FROM pg_roles WHERE rolname = current_user"
        ):
            pytest.skip("database role cannot create a test role")
        store = PostgresEventStore(
            PostgresEventStoreConfig(events_table=args["events_table"]), provider
        )
        await store.append("s", [DomainEvent()])
        installed = await install_publication_schema(conn, **args)
        role = "pub_role_" + uuid4().hex
        await admin.execute(f'CREATE ROLE "{role}" NOLOGIN')
        try:
            await admin.execute(
                f'GRANT USAGE ON SCHEMA "{installed.schema}" TO "{role}"'
            )
            await admin.execute(
                f'GRANT SELECT, UPDATE, DELETE ON "{args["events_table"]}" TO "{role}"'
            )
            await admin.execute(
                f'GRANT SELECT, INSERT ON "{args["feed_table"]}" TO "{role}"'
            )
            await admin.execute(
                f'GRANT SELECT, UPDATE ON "{args["counter_table"]}" TO "{role}"'
            )
            await conn.execute(f'SET ROLE "{role}"')
            with pytest.raises(asyncpg.RaiseError, match="history is immutable"):
                await conn.execute(f'DELETE FROM "{args["events_table"]}"')
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await conn.execute(
                    f'ALTER TABLE "{args["events_table"]}" DISABLE TRIGGER "{installed.trigger}"'
                )
            assert await PostgresEventPublication(conn, **args).publish_batch() == 1
        finally:
            await conn.execute("RESET ROLE")
            await admin.execute(f'DROP OWNED BY "{role}"')
            await admin.execute(f'DROP ROLE "{role}"')


async def test_invalid_retained_sequence_fails_without_creating_feed():
    async with fixture() as (conn, admin, _, args):
        await admin.execute(
            f'INSERT INTO "{args["events_table"]}" '
            "(global_sequence, stream_id, stream_version, event_id, event_type, event_data, metadata) "
            "VALUES (-1, 's', 1, 'id', 'Event', '{}'::bytea, '{}'::bytea)"
        )
        with pytest.raises(EventStoreError, match="Invalid retained"):
            await install_publication_schema(conn, **args)
        assert (
            await admin.fetchval("SELECT to_regclass($1)", args["feed_table"]) is None
        )


async def test_concurrent_installers_leave_one_complete_schema():
    async with fixture() as (conn, admin, _, args):
        outcomes = await asyncio.wait_for(
            asyncio.gather(
                install_publication_schema(conn, **args),
                install_publication_schema(admin, **args),
                return_exceptions=True,
            ),
            10,
        )
        assert sum(isinstance(value, EventStoreError) for value in outcomes) == 1
        assert sum(not isinstance(value, BaseException) for value in outcomes) == 1
        publication = PostgresEventPublication(conn, **args)
        assert (await publication.audit()).last_position == 0
        assert (
            await admin.fetchval(
                "SELECT count(*) FROM pg_trigger WHERE tgrelid=$1::regclass AND tgname=$2 AND tgenabled='O'",
                args["events_table"],
                "quadkit_publication_retention",
            )
            == 1
        )


async def test_malformed_ddl_acknowledgement_rolls_back_created_objects():
    async with fixture() as (conn, admin, _, args):

        class MalformedAck:
            def __getattr__(self, name):
                return getattr(conn, name)

            async def execute(self, statement):
                response = await conn.execute(statement)
                return True if statement.startswith("CREATE TABLE") else response

        with pytest.raises(EventStoreError, match="installation acknowledgement"):
            await install_publication_schema(MalformedAck(), **args)
        assert (
            await admin.fetchval("SELECT to_regclass($1)", args["counter_table"])
            is None
        )
        assert (
            await admin.fetchval("SELECT to_regclass($1)", args["feed_table"]) is None
        )
        assert (
            await admin.fetchval(
                "SELECT count(*) FROM pg_trigger WHERE tgrelid=$1::regclass AND NOT tgisinternal",
                args["events_table"],
            )
            == 0
        )


async def test_row_level_security_source_is_refused():
    async with fixture() as (conn, admin, _, args):
        await admin.execute(
            f'ALTER TABLE "{args["events_table"]}" ENABLE ROW LEVEL SECURITY'
        )
        with pytest.raises(EventStoreError, match="Unsupported publication source"):
            await install_publication_schema(conn, **args)
        assert (
            await admin.fetchval("SELECT to_regclass($1)", args["feed_table"]) is None
        )


@pytest.mark.parametrize("stage", ["ddl", "commit"])
async def test_swallowed_cancellation_requires_install_reconciliation(stage):
    async with fixture() as (conn, admin, _, args):
        reached = asyncio.Event()

        class SwallowInstall:
            def __getattr__(self, name):
                return getattr(conn, name)

            async def pause(self, value):
                reached.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    return value

            async def execute(self, statement):
                result = await conn.execute(statement)
                if (
                    stage == "ddl"
                    and statement.startswith("CREATE TABLE")
                    and not reached.is_set()
                ):
                    return await self.pause(result)
                return result

            @asynccontextmanager
            async def transaction(self, **kwargs):
                async with conn.transaction(**kwargs):
                    yield
                if stage == "commit":
                    await self.pause(None)

        running = asyncio.create_task(
            install_publication_schema(SwallowInstall(), **args)
        )
        await asyncio.wait_for(reached.wait(), 5)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        assert conn.is_closed()
        feed = await admin.fetchval("SELECT to_regclass($1)", args["feed_table"])
        counter = await admin.fetchval("SELECT to_regclass($1)", args["counter_table"])
        assert bool(feed) is (stage == "commit")
        assert bool(counter) is (stage == "commit")
        if stage == "ddl":
            await install_publication_schema(admin, **args)
