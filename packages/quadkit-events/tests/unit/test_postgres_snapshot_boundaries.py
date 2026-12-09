"""PostgreSQL snapshots reject failed acknowledgements and malformed rows."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from quadkit.contracts.data.sql.database import DeleteResult, QueryResult
from quadkit.events.exceptions import EventStoreError
from quadkit.events.stores.postgres.config import PostgresEventStoreConfig
from quadkit.events.stores.postgres.snapshot_store import PostgresSnapshotStore
from quadkit.events.types import Snapshot
from quadkit.serialization import dumps


@asynccontextmanager
async def transaction():
    yield


def make_store(result=None):
    provider = SimpleNamespace(
        transaction=transaction,
        execute=AsyncMock(return_value=result),
        execute_query=AsyncMock(return_value=result),
        execute_delete=AsyncMock(return_value=result),
    )
    return PostgresSnapshotStore(
        PostgresEventStoreConfig(snapshots_table="saved_snapshots"), provider
    )


def sample():
    return Snapshot(
        aggregate_id=uuid4(),
        aggregate_type="Order",
        version=2,
        state={"x": 1},
        timestamp=datetime.now(UTC),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result",
    [
        None,
        QueryResult([], 0, 0.0, True),
        QueryResult([], 1, 0.0, False),
        QueryResult([], True, 0.0, True),
        QueryResult([], 2, 0.0, True),
    ],
)
async def test_save_requires_one_successful_insert(result):
    store = make_store(result)
    with pytest.raises(EventStoreError, match="save PostgreSQL snapshot"):
        await store.save_snapshot(sample())


@pytest.mark.asyncio
async def test_save_rejects_metadata_before_write():
    store = make_store(QueryResult([], 1, 0.0, True))
    snap = sample()
    snap.metadata = {"unpersisted": True}
    with pytest.raises(EventStoreError, match="metadata"):
        await store.save_snapshot(snap)
    store.provider.execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result",
    [
        None,
        QueryResult([], 0, 0.0, False),
        QueryResult([], 1, 0.0, True),
        QueryResult([], True, 0.0, True),
        QueryResult([{}, {}], 2, 0.0, True),
    ],
)
async def test_read_does_not_confuse_failure_with_missing_snapshot(result):
    store = make_store(result)
    with pytest.raises(EventStoreError, match="read PostgreSQL snapshot"):
        await store.get_latest("aggregate")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["identity", "version", "state", "timestamp", "missing"]
)
async def test_wrong_or_corrupt_snapshot_rows_fail_closed(change):
    row = {
        "aggregate_id": "aggregate",
        "aggregate_type": "Order",
        "version": 2,
        "state": dumps({"x": 1}),
        "timestamp": datetime.now(UTC),
    }
    if change == "identity":
        row["aggregate_id"] = "another"
    elif change == "version":
        row["version"] = True
    elif change == "state":
        row["state"] = b'"private"'
    elif change == "timestamp":
        row["timestamp"] = "invalid"
    else:
        del row["state"]
    store = make_store(QueryResult([row], 1, 0.0, True))
    with pytest.raises(
        EventStoreError, match="Invalid PostgreSQL snapshot row"
    ) as caught:
        await store.get_by_version("aggregate", 2)
    assert "private" not in str(caught.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result",
    [
        None,
        DeleteResult(0, 0.0, False),
        DeleteResult(-1, 0.0, True),
        DeleteResult(True, 0.0, True),
    ],
)
async def test_delete_requires_valid_acknowledgement(result):
    store = make_store(result)
    with pytest.raises(EventStoreError, match="delete PostgreSQL snapshots"):
        await store.delete("aggregate")
    store.provider.execute_delete.assert_awaited_once_with(
        "saved_snapshots", "aggregate_id = $1", ["aggregate"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("keep_count", [-1, True, 1.2, "1"])
async def test_retention_rejects_invalid_keep_counts_before_query(keep_count):
    store = make_store(DeleteResult(0, 0.0, True))
    with pytest.raises(ValueError, match="keep_count"):
        await store.delete_old_snapshots("aggregate", keep_count)
    store.provider.execute_delete.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [-1, True, 1.2, "1"])
async def test_invalid_version_rejected_before_query(version):
    store = make_store(QueryResult([], 0, 0.0, True))
    with pytest.raises(ValueError, match="version"):
        await store.get_by_version("aggregate", version)
    store.provider.execute_query.assert_not_awaited()
