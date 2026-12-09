"""Checkpoint identity, cache envelopes, and SQL listing boundaries."""

from datetime import UTC, datetime
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from quadkit.contracts.data.sql.database import QueryResult
from quadkit.contracts.workflow.content_checkpoint import (
    ContentCheckpointEntry,
    ContentCheckpointKey,
)
from quadkit.result import Ok
from quadkit.workflow.checkpoint import (
    CacheContentCheckpointStore,
    ContentCheckpointCacheError,
)
from quadkit.workflow.checkpoint.store_database import DatabaseContentCheckpointStore
from quadkit.workflow.checkpoint.store_memory import InMemoryContentCheckpointStore


def key(stage, tenant):
    return ContentCheckpointKey(stage, tenant, b"a" * 32, b"b" * 32)


def entry():
    return ContentCheckpointEntry({"safe": True}, None, datetime.now(UTC), "1", 1)


def test_injective_canonical_format_and_strict_parse():
    keys = [key("stage", t) for t in (None, "", "_global", "a|b", "%_")]
    keys += [key("stage|a", "b"), key("stage2", "a|b"), key("stáge", "租户")]
    assert len({k.as_str() for k in keys}) == len(keys)
    assert all(ContentCheckpointKey.from_str(k.as_str()) == k for k in keys)
    for value in (
        "stage|_global|" + "61" * 32 + "|" + "62" * 32,
        keys[0].as_str().upper(),
        keys[0].as_str() + "|x",
    ):
        with pytest.raises(ValueError, match="invalid content checkpoint key"):
            ContentCheckpointKey.from_str(value)
    with pytest.raises(ValueError, match="32 bytes"):
        ContentCheckpointKey("stage", None, b"x", b"y" * 32)


@pytest.mark.asyncio
async def test_memory_listing_and_scope():
    store = InMemoryContentCheckpointStore()
    keys = [key("a|%", t) for t in (None, "", "_global", "x|y")] + [key("a", "|%|x")]
    for k in keys:
        await store.set(k, entry())
    assert set(await store.list_by_stage("a|%")) == set(keys[:-1])
    assert list(await store.list_by_stage("a|%", "")) == [keys[1]]
    assert await store.get(key("a|%", "absent")) is None
    with pytest.raises(ValueError, match="non-negative"):
        await store.list_by_stage("a|%", limit=-1)


class SQLiteProvider:
    name = "sqlite"

    def __init__(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row

    async def execute(self, sql, params=None):
        self.conn.execute(sql, params or [])
        self.conn.commit()
        return QueryResult(rows=[], row_count=0, execution_time=0, success=True)

    async def execute_query(self, sql, params=None):
        rows = [dict(row) for row in self.conn.execute(sql, params or [])]
        return QueryResult(
            rows=rows, row_count=len(rows), execution_time=0, success=True
        )


@pytest.mark.asyncio
async def test_real_sqlite_scope_like_wildcards_and_legacy_table():
    provider = SQLiteProvider()
    provider.conn.execute(
        "CREATE TABLE workflow_content_checkpoints (key_str TEXT PRIMARY KEY, entry_json TEXT)"
    )
    provider.conn.execute(
        "INSERT INTO workflow_content_checkpoints VALUES (?, ?)",
        (key("stage%_", None).as_str(), "{}"),
    )
    store = DatabaseContentCheckpointStore(provider)
    assert await store.get(key("stage%_", None)) is None
    keys = [key("stage%_", t) for t in (None, "", "_global", "x|y")] + [
        key("stageXX", "x|y")
    ]
    for k in keys:
        await store.set(k, entry())
    assert set(await store.list_by_stage("stage%_")) == set(keys[:-1])
    assert list(await store.list_by_stage("stage%_", "")) == [keys[1]]
    assert (await store.get(keys[0])).output == {"safe": True}
    provider.conn.close()


@pytest.mark.asyncio
async def test_listing_and_reads_reject_wrong_scope_and_bad_response():
    provider = SimpleNamespace(
        name="sqlite",
        execute=AsyncMock(
            return_value=QueryResult(
                rows=[], row_count=0, execution_time=0, success=True
            )
        ),
        execute_query=AsyncMock(),
    )
    store = DatabaseContentCheckpointStore(provider)
    bad = key("other", "x")
    provider.execute_query.return_value = QueryResult(
        rows=[{"key_str": bad.as_str()}], row_count=1, execution_time=0, success=True
    )
    with pytest.raises(RuntimeError):
        await store.list_by_stage("stage")
    with pytest.raises(RuntimeError):
        await store.get(key("stage", "x"))
    provider.execute_query.return_value = QueryResult(
        rows=[], row_count=0, execution_time=0, success=False
    )
    with pytest.raises(RuntimeError):
        await store.list_by_stage("stage")


@pytest.mark.asyncio
async def test_legacy_cache_payload_cannot_be_adopted_at_v2_key():
    store = CacheContentCheckpointStore(
        SimpleNamespace(
            get=AsyncMock(
                return_value=Ok('{"output":{},"completed_at":"2026-01-01T00:00:00"}')
            )
        )
    )
    with pytest.raises(ContentCheckpointCacheError):
        await store.get(key("stage", None))
