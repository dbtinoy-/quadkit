"""Checkpoint persistence against real PostgreSQL and explicit test schemas."""

from __future__ import annotations

import os
from uuid import uuid4

import asyncpg
import pytest

from quadkit.events.exceptions import EventStoreError
from quadkit.events.stores.checkpoints import SqlCheckpointStore

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.environ.get("QUADKIT_TEST_POSTGRES_URL"),
        reason="QUADKIT_TEST_POSTGRES_URL is required",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["insert", "update"])
async def test_real_postgres_suppressed_checkpoint_write(operation):
    suffix = uuid4().hex
    table, function = f"ck_{suffix}", f"ck_fn_{suffix}"
    conn = await asyncpg.connect(os.environ["QUADKIT_TEST_POSTGRES_URL"])
    try:
        await conn.execute(
            f'CREATE TABLE "{table}" (name TEXT PRIMARY KEY, position BIGINT, updated_at TIMESTAMPTZ)'
        )
        store = SqlCheckpointStore(conn, table)
        assert await store.get_checkpoint("missing") == 0
        await conn.execute(f'INSERT INTO "{table}" VALUES ($1, NULL, now())', "corrupt")
        with pytest.raises(EventStoreError, match="non-negative integer"):
            await store.get_checkpoint("corrupt")
        with pytest.raises(EventStoreError, match="non-negative integer"):
            await store.list_checkpoints()
        await conn.execute(f'DELETE FROM "{table}" WHERE name = $1', "corrupt")
        if operation == "update":
            await store.save_checkpoint("name", 1)
            assert await store.list_checkpoints() == {"name": 1}
        await conn.execute(
            f'CREATE FUNCTION "{function}"() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NULL; END $$'
        )
        await conn.execute(
            f'CREATE TRIGGER reject_checkpoint BEFORE {operation.upper()} ON "{table}" FOR EACH ROW EXECUTE FUNCTION "{function}"()'
        )
        with pytest.raises(EventStoreError, match="acknowledgement"):
            await store.save_checkpoint("name", 2)
        assert await store.get_checkpoint("name") == (1 if operation == "update" else 0)
    finally:
        await conn.execute(f'DROP TABLE IF EXISTS "{table}"')
        await conn.execute(f'DROP FUNCTION IF EXISTS "{function}"()')
        await conn.close()


@pytest.mark.asyncio
async def test_postgres_save_ambient_transaction_and_lost_acknowledgement():
    table = f"ck_{uuid4().hex}"
    conn = await asyncpg.connect(os.environ["QUADKIT_TEST_POSTGRES_URL"])
    observer = await asyncpg.connect(os.environ["QUADKIT_TEST_POSTGRES_URL"])
    try:
        await conn.execute(
            f'CREATE TABLE "{table}" (name TEXT PRIMARY KEY, position BIGINT, updated_at TIMESTAMPTZ)'
        )
        store = SqlCheckpointStore(conn, table)
        async with conn.transaction():
            with pytest.raises(EventStoreError, match="idle dedicated connection"):
                await store.save_checkpoint("name", 1)
        assert await SqlCheckpointStore(observer, table).get_checkpoint("name") == 0

        class Proxy:
            def is_in_transaction(self):
                return conn.is_in_transaction()

            async def fetchval(self, *args):
                return await conn.fetchval(*args)

            async def execute(self, *args):
                await conn.execute(*args)
                return "INSERT 0 0"

        with pytest.raises(EventStoreError, match="acknowledgement"):
            await SqlCheckpointStore(Proxy(), table).save_checkpoint("name", 7)
        assert await SqlCheckpointStore(observer, table).get_checkpoint("name") == 7
    finally:
        await conn.execute(f'DROP TABLE IF EXISTS "{table}"')
        await observer.close()
        await conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["checkpoint", "lease"])
async def test_postgres_delete_boundaries_and_unknown_outcome(operation):
    suffix = uuid4().hex
    table, function = f"ck_{suffix}", f"ck_fn_{suffix}"
    conn = await asyncpg.connect(os.environ["QUADKIT_TEST_POSTGRES_URL"])
    observer = await asyncpg.connect(os.environ["QUADKIT_TEST_POSTGRES_URL"])
    try:
        await conn.execute(
            f'CREATE TABLE "{table}" (name TEXT PRIMARY KEY, position BIGINT, updated_at TIMESTAMPTZ)'
        )
        await conn.execute(
            f'CREATE TABLE "{table}_locks" (name TEXT PRIMARY KEY, owner TEXT NOT NULL, expires_at DOUBLE PRECISION NOT NULL)'
        )
        store = SqlCheckpointStore(conn, table)
        await store.save_checkpoint("name", 9)
        assert await store.acquire_lock("group", "owner")
        async with conn.transaction():
            delete = (
                store.delete_checkpoint("name")
                if operation == "checkpoint"
                else store.release_lock("group", "owner")
            )
            with pytest.raises(EventStoreError, match="idle dedicated connection"):
                await delete
        assert await SqlCheckpointStore(observer, table).get_checkpoint("name") == 9
        assert not await SqlCheckpointStore(observer, table).acquire_lock(
            "group", "other"
        )

        await conn.execute(
            f'CREATE FUNCTION "{function}"() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NULL; END $$'
        )
        target = table if operation == "checkpoint" else f"{table}_locks"
        await conn.execute(
            f'CREATE TRIGGER ignore_deletion BEFORE DELETE ON "{target}" FOR EACH ROW EXECUTE FUNCTION "{function}"()'
        )
        if operation == "checkpoint":
            await store.delete_checkpoint(
                "name"
            )  # Zero is also allowed for a missing row.
            assert await SqlCheckpointStore(observer, table).get_checkpoint("name") == 9
        else:
            with pytest.raises(EventStoreError, match="deletion acknowledgement"):
                await store.release_lock("group", "owner")
            assert (
                await observer.fetchval(f'SELECT owner FROM "{table}_locks"') == "owner"
            )
        await conn.execute(f'DROP TRIGGER ignore_deletion ON "{target}"')

        class Proxy:
            def is_in_transaction(self):
                return conn.is_in_transaction()

            async def fetchval(self, *args):
                return await conn.fetchval(*args)

            async def execute(self, *args):
                await conn.execute(*args)
                raise RuntimeError("lost response after delete")

        guarded = SqlCheckpointStore(Proxy(), table)
        delete = (
            guarded.delete_checkpoint("name")
            if operation == "checkpoint"
            else guarded.release_lock("group", "owner")
        )
        with pytest.raises(RuntimeError, match="lost response"):
            await delete
        if operation == "checkpoint":
            assert await SqlCheckpointStore(observer, table).get_checkpoint("name") == 0
        else:
            assert await SqlCheckpointStore(observer, table).acquire_lock(
                "group", "other"
            )
    finally:
        await conn.execute(f'DROP TABLE IF EXISTS "{table}_locks"')
        await conn.execute(f'DROP TABLE IF EXISTS "{table}"')
        await conn.execute(f'DROP FUNCTION IF EXISTS "{function}"()')
        await observer.close()
        await conn.close()
