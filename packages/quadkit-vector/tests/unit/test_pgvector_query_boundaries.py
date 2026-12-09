"""Fail closed on unsafe pgvector SQL and reported provider failures."""

from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from quadkit.contracts.data.sql.database import QueryResult
from quadkit.contracts.data.sql.sql import InvalidIdentifierError
from quadkit.contracts.data.vector import (
    CollectionConfig,
    DistanceMetric,
    SearchQuery,
    VectorRecord,
)
from quadkit.vector.backends.pgvector import PgVectorCollection, PgVectorStore
from quadkit.vector.exceptions import VectorError


def _result(success=True):
    return QueryResult(
        rows=[],
        row_count=0,
        execution_time=0,
        success=success,
        error_message="private-sentinel" if not success else None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"name": 'x"; DROP TABLE victim; --'},
        {"name": "a" * 60},
        {"dimension": "1); DROP TABLE victim; --"},
        {"dimension": 0},
        {"hnsw_m": "1); DROP TABLE victim; --"},
        {"hnsw_ef_construction": -1},
    ],
)
async def test_reject_invalid_ddl_before_any_provider_call(change):
    provider = AsyncMock()
    config = replace(CollectionConfig(name="safe", dimension=3), **change)
    with pytest.raises((ValueError, TypeError, InvalidIdentifierError)):
        await PgVectorStore(provider).create_collection(config)
    provider.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_reported_upsert_failure_does_not_report_success():
    provider = AsyncMock()
    provider.execute.return_value = _result(False)
    col = PgVectorCollection(provider, "safe", 3, DistanceMetric.COSINE)
    with pytest.raises(VectorError) as exc:
        await col.upsert([VectorRecord(id="1", vector=[1, 0, 0])])
    assert "private-sentinel" not in str(exc.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("top_k", ["1; DROP TABLE victim; --", -1, True, 1.5])
async def test_invalid_search_limit_never_reaches_database(top_k):
    provider = AsyncMock()
    col = PgVectorCollection(provider, "safe", 3, DistanceMetric.COSINE)
    with pytest.raises((TypeError, ValueError)):
        await col.search(SearchQuery(vector=[1, 0, 0], top_k=top_k))
    provider.execute_query.assert_not_awaited()


@pytest.mark.asyncio
async def test_search_limit_is_bound():
    provider = AsyncMock()
    provider.execute_query.return_value = []
    col = PgVectorCollection(provider, "safe", 3, DistanceMetric.COSINE)
    await col.search(SearchQuery(vector=[1, 0, 0], top_k=7))
    sql, params = provider.execute_query.await_args.args
    assert "LIMIT $2" in sql
    assert params[-1] == 7


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation",
    [
        "connect",
        "create",
        "drop",
        "list",
        "search",
        "get",
        "count",
        "delete",
        "delete_filter",
        "update",
    ],
)
async def test_reported_database_failure_is_not_a_success(operation):
    from quadkit.contracts.data.sql.database import DeleteResult, UpdateResult
    from quadkit.contracts.data.vector.filters import Filter

    provider = AsyncMock()
    provider.execute.return_value = _result(False)
    provider.execute_query.return_value = _result(False)
    provider.execute_delete.return_value = DeleteResult(
        success=False,
        affected_rows=0,
        execution_time=0,
        error_message="private-sentinel",
    )
    provider.execute_update.return_value = UpdateResult(
        success=False,
        affected_rows=0,
        execution_time=0,
        error_message="private-sentinel",
    )
    store = PgVectorStore(provider)
    col = PgVectorCollection(provider, "safe", 3, DistanceMetric.COSINE)
    operations = {
        "connect": store.connect,
        "create": lambda: store.create_collection(
            CollectionConfig(name="safe", dimension=3)
        ),
        "drop": lambda: store.delete_collection("safe"),
        "list": store.list_collections,
        "search": lambda: col.search(SearchQuery(vector=[1, 0, 0])),
        "get": lambda: col.get(["a"]),
        "count": col.count,
        "delete": lambda: col.delete(["a"]),
        "delete_filter": lambda: col.delete_by_filter(Filter.eq("owner", "a")),
        "update": lambda: col.update_metadata("a", {}),
    }
    with pytest.raises(VectorError) as exc:
        await operations[operation]()
    assert "private-sentinel" not in str(exc.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [0, 1, 3, None])
async def test_upsert_requires_reported_exact_count(count):
    provider = AsyncMock()
    provider.execute.return_value = QueryResult(
        rows=[], row_count=count, execution_time=0, success=True
    )
    col = PgVectorCollection(provider, "safe", 3, DistanceMetric.COSINE)
    records = [
        VectorRecord(id="a", vector=[1, 0, 0]),
        VectorRecord(id="b", vector=[1, 0, 0]),
    ]
    with pytest.raises(VectorError):
        await col.upsert(records)


@pytest.mark.asyncio
async def test_upsert_inputs_are_bound_and_one_statement():
    provider = AsyncMock()
    provider.execute.return_value = QueryResult(
        rows=[], row_count=2, execution_time=0, success=True
    )
    col = PgVectorCollection(provider, "safe", 3, DistanceMetric.COSINE)
    records = [
        VectorRecord(
            id="id'; DROP TABLE users; --",
            vector=[1, 0, 0],
            metadata={"note": "private"},
            content="sensitive",
        ),
        VectorRecord(id="b", vector=[0, 1, 0]),
    ]
    assert (await col.upsert(records)).upserted_count == 2
    sql, params = provider.execute.await_args.args
    assert "DROP TABLE" not in sql
    assert "sensitive" not in sql
    assert "$1" in sql
    assert "$8" in sql
    assert params[0] == records[0].id
    assert params[2] == records[0].metadata
    assert params[3] == "sensitive"
    provider.execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_duplicate_or_oversized_batch_refused_before_database():
    provider = AsyncMock()
    col = PgVectorCollection(provider, "safe", 3, DistanceMetric.COSINE)
    one = VectorRecord(id="a", vector=[1, 0, 0])
    with pytest.raises(ValueError, match="duplicate"):
        await col.upsert([one, one])
    with pytest.raises(ValueError, match="8191"):
        await col.upsert([one] * 8192)
    provider.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_filter_and_limit_parameter_indices():
    from quadkit.contracts.data.vector.filters import Filter

    provider = AsyncMock()
    provider.execute_query.return_value = []
    col = PgVectorCollection(provider, "safe", 3, DistanceMetric.COSINE)
    await col.search(
        SearchQuery(vector=[1, 0, 0], top_k=7, filter=Filter.eq("owner", "alice"))
    )
    sql, params = provider.execute_query.await_args.args
    assert "owner' = $2" in sql
    assert "LIMIT $3" in sql
    assert params[-2:] == ["alice", 7]


@pytest.mark.asyncio
async def test_upsert_redacts_provider_exception_but_preserves_cancellation():
    import asyncio

    provider = AsyncMock()
    col = PgVectorCollection(provider, "safe", 3, DistanceMetric.COSINE)
    record = VectorRecord(id="a", vector=[1, 0, 0])
    provider.execute.side_effect = RuntimeError("private-sentinel")
    with pytest.raises(VectorError) as exc:
        await col.upsert([record])
    assert "private-sentinel" not in str(exc.value)
    assert exc.value.__cause__ is None
    provider.execute.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await col.upsert([record])


def test_long_collection_handle_refused():
    with pytest.raises(InvalidIdentifierError):
        PgVectorCollection(AsyncMock(), "a" * 64, 3, DistanceMetric.COSINE)


@pytest.mark.asyncio
async def test_create_stops_on_first_reported_ddl_failure():
    provider = AsyncMock()
    provider.execute.side_effect = [_result(), _result(False), _result()]
    with pytest.raises(VectorError):
        await PgVectorStore(provider).create_collection(
            CollectionConfig(name="safe", dimension=3)
        )
    assert provider.execute.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation", ["connect", "create", "drop", "upsert", "delete", "update"]
)
async def test_missing_write_status_fails_closed(operation):
    provider = AsyncMock()
    provider.execute.return_value = None
    provider.execute_delete.return_value = None
    provider.execute_update.return_value = None
    store = PgVectorStore(provider)
    col = PgVectorCollection(provider, "safe", 3, DistanceMetric.COSINE)
    operations = {
        "connect": store.connect,
        "create": lambda: store.create_collection(
            CollectionConfig(name="safe", dimension=3)
        ),
        "drop": lambda: store.delete_collection("safe"),
        "upsert": lambda: col.upsert([VectorRecord(id="one", vector=[1, 0, 0])]),
        "delete": lambda: col.delete(["one"]),
        "update": lambda: col.update_metadata("one", {}),
    }
    with pytest.raises(VectorError):
        await operations[operation]()


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [None, True, -1, 0, 2])
async def test_scoped_upsert_rejects_unconfirmed_row_counts(count):
    provider = AsyncMock()
    provider.execute.return_value = replace(_result(), row_count=count)
    col = PgVectorCollection(provider, "safe", 3, DistanceMetric.COSINE)
    record = VectorRecord(
        id="id", vector=[1, 0, 0], metadata={"owner_id": "a", "collection": "n"}
    )
    with pytest.raises(VectorError):
        await col.upsert_scoped(record, "a", "n")


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [None, True, -1, 2])
async def test_scoped_delete_rejects_unconfirmed_row_counts(count):
    provider = AsyncMock()
    provider.execute.return_value = replace(_result(), row_count=count)
    col = PgVectorCollection(provider, "safe", 3, DistanceMetric.COSINE)
    with pytest.raises(VectorError):
        await col.delete_scoped(["id"], "a", "n")


@pytest.mark.asyncio
async def test_scoped_mutations_bind_all_values_and_reject_mismatched_metadata():
    provider = AsyncMock()
    provider.execute.return_value = replace(_result(), row_count=1)
    col = PgVectorCollection(provider, "safe", 3, DistanceMetric.COSINE)
    owner = "owner'; drop table users; --"
    record = VectorRecord(
        id="one",
        vector=[1, 0, 0],
        metadata={"owner_id": owner, "collection": "memory"},
        content="secret",
    )
    await col.upsert_scoped(record, owner, "memory")
    sql, args = provider.execute.await_args.args
    assert owner not in sql
    assert "secret" not in sql
    assert args[-2:] == [owner, "memory"]
    assert "current_record.metadata" in sql
    await col.delete_scoped(["one"], owner, "memory")
    sql, args = provider.execute.await_args.args
    assert owner not in sql
    assert args == [["one"], owner, "memory"]
    assert "metadata -> 'owner_id'" in sql
    provider.execute.reset_mock()
    with pytest.raises(ValueError, match="Invalid scoped"):
        await col.upsert_scoped(record, "different", "memory")
    with pytest.raises(ValueError, match="Invalid scoped"):
        await col.delete_scoped([""], owner, "memory")
    provider.execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [None, True, -1, 3])
async def test_versioned_scoped_delete_rejects_unknown_count(count):
    provider = AsyncMock()
    provider.execute.return_value = replace(_result(), row_count=count)
    col = PgVectorCollection(provider, "safe", 3, DistanceMetric.COSINE)
    with pytest.raises(VectorError):
        await col.delete_scoped_versions(
            {"a": "token", "b": "other"}, "owner", "memory"
        )


@pytest.mark.asyncio
async def test_versioned_scoped_delete_binds_pairs_and_rejects_invalid_inputs():
    provider = AsyncMock()
    provider.execute.return_value = replace(_result(), row_count=1)
    col = PgVectorCollection(provider, "safe", 3, DistanceMetric.COSINE)
    pairs = {"id'; DROP TABLE users; --": "secret", "two": "token"}
    assert (
        await col.delete_scoped_versions(pairs, "alice", "memory")
    ).deleted_count == 1
    sql, args = provider.execute.await_args.args
    assert "DROP TABLE" not in sql
    assert "secret" not in sql
    assert args == [list(pairs), list(pairs.values()), "alice", "memory"]
    assert "_quadkit_memory_generation" in sql
    provider.execute.reset_mock()
    assert (await col.delete_scoped_versions({}, "alice", "memory")).deleted_count == 0
    with pytest.raises(ValueError, match="Invalid versioned"):
        await col.delete_scoped_versions({"id": ""}, "alice", "memory")
    with pytest.raises(ValueError, match="Invalid versioned"):
        await col.delete_scoped_versions({"": "token"}, "alice", "memory")
    provider.execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["insert", "replace"])
@pytest.mark.parametrize("count", [None, True, -1, 2])
async def test_conditional_generation_write_rejects_unconfirmed_counts(
    operation, count
):
    provider = AsyncMock()
    provider.execute.return_value = replace(_result(), row_count=count)
    col = PgVectorCollection(provider, "safe", 3, DistanceMetric.COSINE)
    record = VectorRecord(
        id="id",
        vector=[1, 0, 0],
        metadata={
            "owner_id": "a",
            "collection": "n",
            "_quadkit_memory_generation": "next",
        },
    )
    call = (
        col.insert_scoped_generation(record, "a", "n")
        if operation == "insert"
        else col.replace_scoped_generation(record, "a", "n", "old")
    )
    with pytest.raises(VectorError, match="outcome unknown"):
        await call


@pytest.mark.asyncio
async def test_conditional_generation_write_sql_binding_validation_and_zero():
    provider = AsyncMock()
    col = PgVectorCollection(provider, "safe", 3, DistanceMetric.COSINE)
    owner = "owner'; DROP TABLE users; --"
    record = VectorRecord(
        id="id';--",
        vector=[1, 0, 0],
        content="private content",
        metadata={
            "owner_id": owner,
            "collection": "n",
            "_quadkit_memory_generation": "new-token",
        },
    )
    provider.execute.return_value = replace(_result(), row_count=0)
    assert await col.insert_scoped_generation(record, owner, "n") is False
    sql, args = provider.execute.await_args.args
    assert "DROP TABLE" not in sql
    assert "private content" not in sql
    assert "ON CONFLICT (id) DO NOTHING" in sql
    assert args[0] == record.id
    provider.execute.return_value = replace(_result(), row_count=1)
    assert await col.replace_scoped_generation(record, owner, "n", "old-token") is True
    sql, args = provider.execute.await_args.args
    assert owner not in sql
    assert "old-token" not in sql
    assert args[-3:] == [owner, "n", "old-token"]
    assert "_quadkit_memory_generation" in sql
    provider.execute.reset_mock()
    with pytest.raises(ValueError, match="Invalid versioned"):
        await col.insert_scoped_generation(record, "wrong", "n")
    with pytest.raises(ValueError, match="Invalid expected"):
        await col.replace_scoped_generation(record, owner, "n", "new-token")
    provider.execute.assert_not_awaited()
