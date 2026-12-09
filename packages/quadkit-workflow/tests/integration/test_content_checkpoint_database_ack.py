"""Live SQL checkpoint acknowledgements, corruption and ambiguous outcomes."""

from datetime import UTC, datetime
import os
from uuid import uuid4

import pytest

from quadkit.contracts.data.sql.database import QueryResult
from quadkit.contracts.workflow.content_checkpoint import (
    ContentCheckpointEntry,
    ContentCheckpointKey,
)
from quadkit.sql.providers.postgres_provider import PostgresProvider
from quadkit.sql.providers.sqlite_provider import SQLiteProvider
from quadkit.workflow.checkpoint.store_database import DatabaseContentCheckpointStore


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["sqlite", "postgres"])
async def test_real_provider_acknowledgements_and_ambiguous_write(engine, tmp_path):
    if engine == "postgres" and not os.environ.get("QUADKIT_TEST_POSTGRES_URL"):
        pytest.skip("QUADKIT_TEST_POSTGRES_URL is required")
    provider = (
        PostgresProvider(os.environ["QUADKIT_TEST_POSTGRES_URL"])
        if engine == "postgres"
        else SQLiteProvider(str(tmp_path / "checkpoints.db"))
    )
    table = f"checkpoint_ack_{uuid4().hex}"
    await provider.connect()
    try:
        store = DatabaseContentCheckpointStore(provider, table)
        key = ContentCheckpointKey("scope", None, b"a" * 32, b"b" * 32)
        entry = ContentCheckpointEntry(
            {"nested": [1]}, None, datetime.now(UTC), "v1", 1
        )
        await store.set(key, entry)
        await store.set(key, entry)  # valid zero-row conflict
        assert (await store.get(key)).output == {"nested": [1]}
        await store.evict(key)
        await store.evict(key)  # idempotent zero-row delete
        assert await store.get(key) is None

        real_execute = provider.execute

        async def lost_ack(sql, params=None):
            actual = await real_execute(sql, params)
            if sql.lstrip().upper().startswith("INSERT"):
                return QueryResult(
                    rows=[],
                    row_count=actual.row_count,
                    execution_time=0,
                    success=False,
                    error_message="private",
                )
            return actual

        provider.execute = lost_ack
        with pytest.raises(RuntimeError, match="write"):
            await store.set(key, entry)
        provider.execute = real_execute
        assert (await store.get(key)).output == {
            "nested": [1]
        }  # committed despite failed response
        await provider.execute(
            f"UPDATE {table} SET entry_json = ?"
            if engine == "sqlite"
            else f"UPDATE {table} SET entry_json = $1",
            ["[]"],
        )
        with pytest.raises(RuntimeError, match="Invalid content checkpoint entry"):
            await store.get(key)

        # A zero-row acknowledgement cannot distinguish absent/conflicting rows
        # from a trigger deliberately suppressing a write or delete.
        await store.evict(key)
        if engine == "sqlite":
            await provider.execute(
                f"CREATE TRIGGER suppress_insert BEFORE INSERT ON {table} BEGIN SELECT RAISE(IGNORE); END"
            )
        else:
            await provider.execute(
                f"CREATE FUNCTION {table}_suppress() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NULL; END $$"
            )
            await provider.execute(
                f"CREATE TRIGGER suppress_insert BEFORE INSERT ON {table} FOR EACH ROW EXECUTE FUNCTION {table}_suppress()"
            )
        await store.set(key, entry)
        assert await store.get(key) is None
        if engine == "sqlite":
            await provider.execute("DROP TRIGGER suppress_insert")
        else:
            await provider.execute(f"DROP TRIGGER suppress_insert ON {table}")
        await store.set(key, entry)
        if engine == "sqlite":
            await provider.execute(
                f"CREATE TRIGGER suppress_delete BEFORE DELETE ON {table} BEGIN SELECT RAISE(IGNORE); END"
            )
        else:
            await provider.execute(
                f"CREATE TRIGGER suppress_delete BEFORE DELETE ON {table} FOR EACH ROW EXECUTE FUNCTION {table}_suppress()"
            )
        await store.evict(key)
        assert (await store.get(key)).output == {"nested": [1]}
    finally:
        await provider.execute(f"DROP TABLE IF EXISTS {table}")  # noqa: S608 - generated identifier
        if engine == "postgres":
            await provider.execute(f"DROP FUNCTION IF EXISTS {table}_suppress()")
        await provider.disconnect()
