"""Production PostgreSQL snapshot store using an explicit compatible schema."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
import os
from uuid import uuid4

import pytest

from quadkit.contracts.data.sql.database import DeleteResult, QueryResult
from quadkit.events.exceptions import EventStoreError
from quadkit.events.stores.postgres.config import PostgresEventStoreConfig
from quadkit.events.stores.postgres.snapshot_store import PostgresSnapshotStore
from quadkit.events.types import Snapshot
from quadkit.sql.providers.postgres_provider import PostgresProvider

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.environ.get("QUADKIT_TEST_POSTGRES_URL"),
        reason="QUADKIT_TEST_POSTGRES_URL is required",
    ),
]


def snap(aggregate_id, version, state=None):
    return Snapshot(
        aggregate_id=aggregate_id,
        aggregate_type="Order",
        version=version,
        state=state or {"v": version},
        timestamp=datetime.now(UTC),
    )


@pytest.mark.asyncio
async def test_snapshot_roundtrip_cleanup_and_ambiguous_commits():
    suffix = uuid4().hex
    table, function = f"sn_{suffix}", f"sn_fn_{suffix}"
    first = PostgresProvider(os.environ["QUADKIT_TEST_POSTGRES_URL"])
    observer = PostgresProvider(os.environ["QUADKIT_TEST_POSTGRES_URL"])
    await first.connect()
    await observer.connect()
    original_execute = first.execute
    original_delete = first.execute_delete
    original_tx = first.transaction
    try:
        await first.execute(
            f'CREATE TABLE "{table}" (aggregate_id TEXT NOT NULL, aggregate_type TEXT NOT NULL, '
            "version INTEGER NOT NULL, state BYTEA NOT NULL, timestamp TIMESTAMPTZ NOT NULL, "
            "PRIMARY KEY (aggregate_id, version))"
        )
        store = PostgresSnapshotStore(
            PostgresEventStoreConfig(snapshots_table=table), first
        )
        reader = PostgresSnapshotStore(
            PostgresEventStoreConfig(snapshots_table=table), observer
        )
        aggregate, other = uuid4(), uuid4()
        assert await reader.get_latest(str(aggregate)) is None
        for version in (1, 2, 3):
            await store.save_snapshot(snap(aggregate, version))
        await store.save_snapshot(snap(other, 1))
        await store.save_snapshot(snap(aggregate, 3, {"updated": True}))
        latest = await reader.get_latest(str(aggregate))
        assert latest is not None
        assert latest.version == 3
        assert latest.state == {"updated": True}
        assert (await reader.get_by_version(aggregate, 1)).state == {"v": 1}
        assert await reader.get_by_version(aggregate, 4) is None
        assert await store.delete_old_snapshots(aggregate, keep_count=1) == 2
        assert await reader.get_by_version(aggregate, 2) is None
        assert await reader.get_latest(str(other)) is not None

        # A rejected insert or update must not be acknowledged as saved.
        await first.execute(
            f'CREATE FUNCTION "{function}"() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NULL; END $$'
        )
        await first.execute(
            f'CREATE TRIGGER reject_save BEFORE INSERT OR UPDATE ON "{table}" FOR EACH ROW EXECUTE FUNCTION "{function}"()'
        )
        with pytest.raises(EventStoreError, match="save PostgreSQL snapshot"):
            await store.save_snapshot(snap(aggregate, 4))
        assert await reader.get_by_version(aggregate, 4) is None
        await first.execute(f'DROP TRIGGER reject_save ON "{table}"')

        async def malformed_execute(*args, **kwargs):
            await original_execute(*args, **kwargs)
            return QueryResult([], 0, 0.0, True)

        first.execute = malformed_execute
        with pytest.raises(EventStoreError, match="save PostgreSQL snapshot"):
            await store.save_snapshot(snap(aggregate, 4))
        first.execute = original_execute
        assert await reader.get_by_version(aggregate, 4) is None

        async def malformed_delete(*args, **kwargs):
            await original_delete(*args, **kwargs)
            return DeleteResult(True, 0.0, True)

        first.execute_delete = malformed_delete
        with pytest.raises(EventStoreError, match="delete PostgreSQL snapshots"):
            await store.delete(aggregate)
        first.execute_delete = original_delete
        assert await reader.get_latest(str(aggregate)) is not None

        @asynccontextmanager
        async def committed_but_lost():
            async with original_tx():
                yield
            raise RuntimeError("response lost after commit")

        first.transaction = committed_but_lost
        with pytest.raises(RuntimeError, match="response lost"):
            await store.save_snapshot(snap(aggregate, 4))
        first.transaction = original_tx
        assert (await reader.get_by_version(aggregate, 4)).version == 4
        assert await store.delete_old_snapshots(aggregate, 0) == 2
        assert await reader.get_latest(str(aggregate)) is None
        await first.execute(
            f'CREATE TRIGGER reject_delete BEFORE DELETE ON "{table}" FOR EACH ROW EXECUTE FUNCTION "{function}"()'
        )
        await store.delete(other)  # zero also means absent, so suppression is ambiguous
        assert await reader.get_latest(str(other)) is not None
        await first.execute(f'DROP TRIGGER reject_delete ON "{table}"')
        await store.delete(other)
        assert await reader.get_latest(str(other)) is None
        await store.delete(other)  # zero deleted is an accepted no-op
    finally:
        first.execute = original_execute
        first.execute_delete = original_delete
        first.transaction = original_tx
        await first.execute(f'DROP TABLE IF EXISTS "{table}"')
        await first.execute(f'DROP FUNCTION IF EXISTS "{function}"()')
        await observer.disconnect()
        await first.disconnect()
