"""Malformed database outcomes and checkpoint copy isolation."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from quadkit.contracts.data.sql.database import DeleteResult, QueryResult
from quadkit.contracts.workflow.content_checkpoint import (
    ContentCheckpointEntry,
    ContentCheckpointKey,
)
from quadkit.workflow.checkpoint.store_database import DatabaseContentCheckpointStore
from quadkit.workflow.checkpoint.store_memory import InMemoryContentCheckpointStore


def key():
    return ContentCheckpointKey("stage", "tenant", b"a" * 32, b"b" * 32)


def entry():
    return ContentCheckpointEntry(
        {"nested": [1]}, None, datetime.now(UTC), "v1", 1, metadata={"nested": [2]}
    )


def result(count=0, success=True):
    return QueryResult(rows=[], row_count=count, execution_time=0, success=success)


def provider():
    return SimpleNamespace(
        name="sqlite",
        execute=AsyncMock(return_value=result()),
        execute_query=AsyncMock(return_value=result()),
        execute_delete=AsyncMock(return_value=DeleteResult(0, 0, True)),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [None, True, result(success=False)])
async def test_schema_failure_does_not_mark_ready(invalid):
    p = provider()
    p.execute.return_value = invalid
    store = DatabaseContentCheckpointStore(p)
    with pytest.raises(RuntimeError, match="initialize"):
        await store.get(key())
    assert not store._schema_ready
    p.execute.return_value = result()
    assert await store.get(key()) is None
    assert p.execute.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid",
    [
        None,
        True,
        result(success=False),
        result(count=True),
        result(count=-1),
        result(count=2),
    ],
)
async def test_insert_rejects_bad_acknowledgement(invalid):
    p = provider()
    p.execute.side_effect = [result(), invalid]
    with pytest.raises(RuntimeError, match="write"):
        await DatabaseContentCheckpointStore(p).set(key(), entry())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid",
    [
        None,
        True,
        DeleteResult(0, 0, False),
        DeleteResult(True, 0, True),
        DeleteResult(2, 0, True),
        DeleteResult(-1, 0, True),
    ],
)
async def test_delete_rejects_bad_acknowledgement(invalid):
    p = provider()
    p.execute_delete.return_value = invalid
    with pytest.raises(RuntimeError, match="evict"):
        await DatabaseContentCheckpointStore(p).evict(key())


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", ["[]", "null", '{"secret":"private"}', "{bad", None])
async def test_corrupt_database_entries_fail_closed_and_redacted(raw):
    p = provider()
    p.execute_query.return_value = QueryResult(
        rows=[{"key_str": key().as_str(), "entry_json": raw}],
        row_count=1,
        execution_time=0,
        success=True,
    )
    with pytest.raises(
        RuntimeError, match="Invalid content checkpoint entry"
    ) as caught:
        await DatabaseContentCheckpointStore(p).get(key())
    assert "private" not in str(caught.value)
    assert caught.value.__cause__ is None


@pytest.mark.asyncio
async def test_memory_store_copies_nested_input_and_output():
    store = InMemoryContentCheckpointStore()
    original = entry()
    await store.set(key(), original)
    original.output["nested"].append(2)
    original.metadata["nested"].append(3)
    got = await store.get(key())
    assert got.output == {"nested": [1]}
    assert got.metadata == {"nested": [2]}
    got.output["nested"].append(5)
    got.metadata["nested"].append(5)
    assert (await store.get(key())).output == {"nested": [1]}
    assert (await store.get(key())).metadata == {"nested": [2]}


@pytest.mark.asyncio
async def test_memory_failed_copy_preserves_old_value():
    class Uncopyable:
        def __deepcopy__(self, memo):
            raise ValueError("uncopyable")

    store = InMemoryContentCheckpointStore()
    await store.set(key(), entry())
    broken = ContentCheckpointEntry(Uncopyable(), None, datetime.now(UTC), "v1", 1)
    with pytest.raises(ValueError, match="uncopyable"):
        await store.set(key(), broken)
    assert (await store.get(key())).output == {"nested": [1]}
