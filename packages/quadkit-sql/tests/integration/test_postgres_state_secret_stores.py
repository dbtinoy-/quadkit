"""Live PostgreSQL tests using the real QuadKit provider."""

import os
from uuid import uuid4

import pytest

from quadkit.contracts.infra.state import StateStoreProtocol
from quadkit.sql.providers.postgres_provider import PostgresProvider
from quadkit.sql.stores.secrets import DatabaseSecretStore
from quadkit.sql.stores.state import DatabaseStateStore

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("QUADKIT_TEST_POSTGRES_URL"),
        reason="live PostgreSQL required",
    ),
]


async def test_postgres_state_crud_bulk_and_database_ttl():
    provider = PostgresProvider(os.environ["QUADKIT_TEST_POSTGRES_URL"])
    await provider.connect()
    table = "test_state_" + uuid4().hex
    store = DatabaseStateStore(provider, table)
    assert isinstance(store, StateStoreProtocol)
    try:
        await store.set_many({"a": {"nested": [1, 2]}, "nil": None}, ttl=60)
        assert await store.get("a") == {"nested": [1, 2]}
        assert await store.get_many(["a", "nil", "missing", "a"]) == {
            "a": {"nested": [1, 2]},
            "nil": None,
        }
        assert await store.exists("nil")
        assert 0 <= await store.ttl("a") <= 59
        assert await store.expire("a", 10)
        assert 0 <= await store.ttl("a") <= 9
        await store.set("a", "permanent")
        assert await store.ttl("a") == -1
        assert await store.delete("a")
        assert not await store.delete("a")
        assert await store.ttl("a") == -2
        await provider.execute(
            f"UPDATE {table} SET expires_at = clock_timestamp() - interval '1 second' WHERE key = $1",
            ["nil"],
        )
        assert not await store.exists("nil")
        assert await store.get_many(["nil"]) == {}
        assert not await store.expire("nil", 10)
        assert not await store.delete("nil")
        assert await store.ttl("nil") == -2
        await store.set("nil", 3, ttl=30)
        assert await store.get("nil") == 3
    finally:
        await provider.execute(f"DROP TABLE IF EXISTS {table}")
        await provider.disconnect()


async def test_postgres_secret_values_bulk_and_lost_response():
    provider = PostgresProvider(os.environ["QUADKIT_TEST_POSTGRES_URL"])
    await provider.connect()
    table = "test_secret_" + uuid4().hex
    store = DatabaseSecretStore(provider, table)
    try:
        await store.set("a'", "top secret")
        await store.set("b", "")
        assert await store.get("a'") == "top secret"
        assert await store.get_bulk("a'", "b", "missing", "b") == {
            "a'": "top secret",
            "b": "",
        }
        await store.delete("b")
        await store.delete("b")
        assert await store.get("b") is None

        class LostReply:
            async def execute_query(self, sql, params=None):
                await provider.execute_query(sql, params)

        with pytest.raises(RuntimeError, match="outcome may be unknown"):
            await DatabaseSecretStore(LostReply(), table, auto_create_tables=False).set(
                "a'", "new"
            )
        assert await store.get("a'") == "new"
    finally:
        await provider.execute(f"DROP TABLE IF EXISTS {table}")
        await provider.disconnect()


async def test_postgres_state_suppressed_row_reports_incomplete_write():
    provider = PostgresProvider(os.environ["QUADKIT_TEST_POSTGRES_URL"])
    await provider.connect()
    table = "test_state_" + uuid4().hex
    fn = "skip_state_" + uuid4().hex
    store = DatabaseStateStore(provider, table)
    try:
        await store.set("start", 0)
        await provider.execute(
            f"CREATE FUNCTION {fn}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN IF NEW.key = 'skip' THEN RETURN NULL; END IF; RETURN NEW; END $$"
        )
        await provider.execute(
            f"CREATE TRIGGER skip_row BEFORE INSERT ON {table} FOR EACH ROW EXECUTE FUNCTION {fn}()"
        )
        with pytest.raises(RuntimeError, match="not fully acknowledged"):
            await store.set_many({"keep": 1, "skip": 2})
        assert await store.get("keep") == 1
        assert await store.get("skip") is None
    finally:
        await provider.execute(f"DROP TABLE IF EXISTS {table}")
        await provider.execute(f"DROP FUNCTION IF EXISTS {fn}()")
        await provider.disconnect()


async def test_postgres_state_write_can_commit_before_bad_acknowledgement():
    provider = PostgresProvider(os.environ["QUADKIT_TEST_POSTGRES_URL"])
    await provider.connect()
    table = "test_state_" + uuid4().hex
    store = DatabaseStateStore(provider, table)
    try:
        await store.set("initial", 0)

        class LostReply:
            async def execute_query(self, sql, params=None):
                await provider.execute_query(sql, params)

        with pytest.raises(RuntimeError, match="outcome may be unknown"):
            await DatabaseStateStore(
                LostReply(), table, auto_create_tables=False
            ).set_many({"a": 1, "b": 2})
        assert await store.get_many(["a", "b"]) == {"a": 1, "b": 2}
    finally:
        await provider.execute(f"DROP TABLE IF EXISTS {table}")
        await provider.disconnect()


async def test_state_expiry_starts_after_conflicting_row_lock_wait():
    import asyncio

    import asyncpg

    url = os.environ["QUADKIT_TEST_POSTGRES_URL"]
    provider = PostgresProvider(url)
    await provider.connect()
    table = "test_state_" + uuid4().hex
    store = DatabaseStateStore(provider, table)
    conn = await asyncpg.connect(url)
    try:
        await store.set("key", "old")
        tx = conn.transaction()
        await tx.start()
        await conn.execute(f"UPDATE {table} SET value = value WHERE key = 'key'")
        attempt = asyncio.create_task(store.set("key", "new", 1))
        await asyncio.sleep(1.2)
        assert not attempt.done()
        await tx.commit()
        await attempt
        assert await store.get("key") == "new"
    finally:
        await conn.close()
        await provider.execute(f"DROP TABLE IF EXISTS {table}")
        await provider.disconnect()


async def test_trigger_modified_state_and_secret_values_are_not_acknowledged():
    provider = PostgresProvider(os.environ["QUADKIT_TEST_POSTGRES_URL"])
    await provider.connect()
    suffix = uuid4().hex
    state_table, secret_table = "test_state_" + suffix, "test_secret_" + suffix
    fn = "rewrite_value_" + suffix
    state, secret = (
        DatabaseStateStore(provider, state_table),
        DatabaseSecretStore(provider, secret_table),
    )
    try:
        await state.set("initial", 0)
        await secret.set("initial", "ok")
        await provider.execute(
            f"CREATE FUNCTION {fn}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN NEW.value := 'tampered'; RETURN NEW; END $$"
        )
        for table in (state_table, secret_table):
            await provider.execute(
                f"CREATE TRIGGER rewrite_row BEFORE INSERT ON {table} FOR EACH ROW EXECUTE FUNCTION {fn}()"
            )
        with pytest.raises(RuntimeError, match="not fully acknowledged"):
            await state.set("key", "expected")
        with pytest.raises(RuntimeError, match="not acknowledged"):
            await secret.set("key", "expected")
        assert await secret.get("key") == "tampered"
    finally:
        await provider.execute(f"DROP TABLE IF EXISTS {state_table}")
        await provider.execute(f"DROP TABLE IF EXISTS {secret_table}")
        await provider.execute(f"DROP FUNCTION IF EXISTS {fn}()")
        await provider.disconnect()
