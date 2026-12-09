"""Opt-in pgvector tests on a disposable PostgreSQL database."""

import os
from uuid import uuid4

import pytest

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("QUADKIT_TEST_PGVECTOR_URL"),
        reason="disposable PostgreSQL with pgvector required",
    ),
]


@pytest.mark.parametrize("kind", ["driver", "service"])
async def test_pgvector_upsert_read_and_failed_batch(kind):
    from quadkit.contracts.data.vector import (
        CollectionConfig,
        SearchQuery,
        VectorRecord,
    )
    from quadkit.contracts.data.vector.filters import Filter
    from quadkit.sql.providers.database_service import DatabaseService
    from quadkit.sql.providers.postgres_provider import PostgresProvider
    from quadkit.vector.backends.pgvector import PgVectorStore
    from quadkit.vector.exceptions import VectorError

    url = os.environ["QUADKIT_TEST_PGVECTOR_URL"]
    provider = PostgresProvider(url) if kind == "driver" else DatabaseService(url)
    if kind == "service":
        await provider.boot()
    store = PgVectorStore(provider)
    await store.connect()
    name = "test_vector_" + uuid4().hex
    try:
        await store.create_collection(CollectionConfig(name=name, dimension=3))
        col = await store.get_collection(name)
        records = [
            VectorRecord(
                id="a",
                vector=[1.0, 0.0, 0.0],
                metadata={"owner_id": "alice"},
                content="a",
            ),
            VectorRecord(
                id="b",
                vector=[0.0, 1.0, 0.0],
                metadata={"owner_id": "bob"},
                content="b",
            ),
        ]
        assert (await col.upsert(records)).upserted_count == 2
        assert {r.id for r in await col.get(["a", "b"])} == {"a", "b"}
        assert len(await col.search(SearchQuery(vector=[1.0, 0.0, 0.0]))) == 2
        assert await col.update_metadata("a", {"owner_id": "alice", "updated": True})
        assert (await col.get(["a"]))[0].metadata == {
            "owner_id": "alice",
            "updated": True,
        }
        assert await col.count() == 2
        # One bad vector must not leave an earlier member of the batch behind.
        with pytest.raises(VectorError):
            await col.upsert(
                [
                    VectorRecord(id="good", vector=[1.0, 0.0, 0.0]),
                    VectorRecord(id="bad", vector=[1.0, 0.0]),
                ]
            )
        assert await col.get(["good"]) == []
        assert (await col.upsert([records[0]])).upserted_count == 1
        assert (await col.get(["a"]))[0].metadata == {"owner_id": "alice"}
        filtered = await col.search(
            SearchQuery(vector=[1.0, 0.0, 0.0], filter=Filter.eq("owner_id", "bob"))
        )
        assert [result.id for result in filtered] == ["b"]
        assert (
            await col.delete_by_filter(Filter.eq("owner_id", "bob"))
        ).deleted_count == 1
        assert (await col.delete(["a"])).deleted_count == 1
        assert await col.count() == 0
    finally:
        await store.delete_collection(name)
        await store.disconnect()


@pytest.mark.parametrize("kind", ["driver", "service"])
async def test_upsert_joins_host_transaction_and_rolls_back(kind):
    import asyncpg

    from quadkit.contracts.data.vector import CollectionConfig, VectorRecord
    from quadkit.sql.providers.database_service import DatabaseService
    from quadkit.sql.providers.postgres_provider import PostgresProvider
    from quadkit.vector.backends.pgvector import PgVectorStore

    url = os.environ["QUADKIT_TEST_PGVECTOR_URL"]
    provider = PostgresProvider(url) if kind == "driver" else DatabaseService(url)
    if kind == "service":
        await provider.boot()
    store = PgVectorStore(provider)
    await store.connect()
    name = "test_vector_" + uuid4().hex
    observer = await asyncpg.connect(url)

    class AbortTransactionError(Exception):
        pass

    try:
        await store.create_collection(CollectionConfig(name=name, dimension=3))
        col = await store.get_collection(name)

        async def abort_after_write():
            async with provider.transaction():
                await col.upsert([VectorRecord(id="pending", vector=[1, 0, 0])])
                assert (
                    await observer.fetchval(
                        f'SELECT count(*) FROM "{name}" WHERE id=$1', "pending"
                    )
                    == 0
                )
                raise AbortTransactionError

        with pytest.raises(AbortTransactionError):
            await abort_after_write()
        assert (
            await observer.fetchval(
                f'SELECT count(*) FROM "{name}" WHERE id=$1', "pending"
            )
            == 0
        )
        await col.upsert([VectorRecord(id="committed", vector=[1, 0, 0])])
        assert (
            await observer.fetchval(
                f'SELECT count(*) FROM "{name}" WHERE id=$1', "committed"
            )
            == 1
        )
    finally:
        await observer.close()
        await store.delete_collection(name)
        await store.disconnect()


async def test_lost_upsert_response_is_unknown_not_a_failed_commit():
    import asyncpg

    from quadkit.contracts.data.sql.database import QueryResult
    from quadkit.contracts.data.vector import (
        CollectionConfig,
        DistanceMetric,
        VectorRecord,
    )
    from quadkit.sql.providers.postgres_provider import PostgresProvider
    from quadkit.vector.backends.pgvector import PgVectorCollection, PgVectorStore
    from quadkit.vector.exceptions import VectorError

    url = os.environ["QUADKIT_TEST_PGVECTOR_URL"]
    provider = PostgresProvider(url)
    store = PgVectorStore(provider)
    await store.connect()
    name = "test_vector_" + uuid4().hex
    observer = await asyncpg.connect(url)

    class LostReply:
        async def execute(self, sql, params):
            result = await provider.execute(sql, params)
            assert result.success
            return QueryResult(
                rows=[],
                row_count=0,
                execution_time=0,
                success=False,
                error_message="private",
            )

    try:
        await store.create_collection(CollectionConfig(name=name, dimension=3))
        col = PgVectorCollection(LostReply(), name, 3, DistanceMetric.COSINE)
        with pytest.raises(VectorError):
            await col.upsert([VectorRecord(id="committed", vector=[1, 0, 0])])
        assert (
            await observer.fetchval(
                f'SELECT count(*) FROM "{name}" WHERE id=$1', "committed"
            )
            == 1
        )
    finally:
        await observer.close()
        await store.delete_collection(name)
        await store.disconnect()


@pytest.mark.parametrize("kind", ["driver", "service"])
async def test_scoped_pgvector_mutations_join_host_transactions(kind):
    import asyncpg

    from quadkit.contracts.data.vector import CollectionConfig, VectorRecord
    from quadkit.sql.providers.database_service import DatabaseService
    from quadkit.sql.providers.postgres_provider import PostgresProvider
    from quadkit.vector.backends.pgvector import PgVectorStore
    from quadkit.vector.exceptions import VectorError

    url = os.environ["QUADKIT_TEST_PGVECTOR_URL"]
    provider = PostgresProvider(url) if kind == "driver" else DatabaseService(url)
    if kind == "service":
        await provider.boot()
    store = PgVectorStore(provider)
    await store.connect()
    observer = await asyncpg.connect(url)
    name = "test_vector_" + uuid4().hex
    try:
        await store.create_collection(CollectionConfig(name=name, dimension=3))
        col = await store.get_collection(name)
        record = VectorRecord(
            id="x", vector=[1, 0, 0], metadata={"owner_id": "a", "collection": "n"}
        )
        await col.upsert_scoped(record, "a", "n")
        assert (await col.upsert_scoped(record, "a", "n")).upserted_count == 1
        with pytest.raises(VectorError):
            await col.upsert_scoped(
                VectorRecord(
                    id="x",
                    vector=[1, 0, 0],
                    metadata={"owner_id": "b", "collection": "n"},
                ),
                "b",
                "n",
            )
        assert (await col.delete_scoped(["x"], "b", "n")).deleted_count == 0
        with pytest.raises(RuntimeError, match="roll back"):  # noqa: PT012 -- verify visibility in transaction
            async with provider.transaction():
                new_record = VectorRecord(
                    id="y",
                    vector=[1, 0, 0],
                    metadata={"owner_id": "a", "collection": "n"},
                )
                await col.upsert_scoped(new_record, "a", "n")
                assert await observer.fetchval(f'SELECT count(*) FROM "{name}"') == 1
                raise RuntimeError("roll back")
        assert await observer.fetchval(f'SELECT count(*) FROM "{name}"') == 1
        with pytest.raises(RuntimeError, match="roll back"):  # noqa: PT012 -- assertions in the transaction verify visibility
            async with provider.transaction():
                assert (await col.delete_scoped(["x"], "a", "n")).deleted_count == 1
                assert await observer.fetchval(f'SELECT count(*) FROM "{name}"') == 1
                raise RuntimeError("roll back")
        assert await observer.fetchval(f'SELECT count(*) FROM "{name}"') == 1
    finally:
        await observer.close()
        await store.delete_collection(name)
        await store.disconnect()


@pytest.mark.parametrize("kind", ["driver", "service"])
async def test_versioned_delete_matches_exact_pairs_scope_and_rolls_back(kind):
    import asyncpg

    from quadkit.contracts.data.vector import CollectionConfig, VectorRecord
    from quadkit.sql.providers.database_service import DatabaseService
    from quadkit.sql.providers.postgres_provider import PostgresProvider
    from quadkit.vector.backends.pgvector import PgVectorStore

    url = os.environ["QUADKIT_TEST_PGVECTOR_URL"]
    provider = PostgresProvider(url) if kind == "driver" else DatabaseService(url)
    if kind == "service":
        await provider.boot()
    store = PgVectorStore(provider)
    await store.connect()
    observer = await asyncpg.connect(url)
    name = "test_vector_" + uuid4().hex
    try:
        await store.create_collection(CollectionConfig(name=name, dimension=3))
        col = await store.get_collection(name)
        records = [
            VectorRecord(
                id="a",
                vector=[1, 0, 0],
                metadata={
                    "owner_id": "alice",
                    "collection": "memory",
                    "_quadkit_memory_generation": "v1",
                },
            ),
            VectorRecord(
                id="b",
                vector=[1, 0, 0],
                metadata={
                    "owner_id": "alice",
                    "collection": "memory",
                    "_quadkit_memory_generation": "v2",
                },
            ),
            VectorRecord(
                id="foreign",
                vector=[1, 0, 0],
                metadata={
                    "owner_id": "bob",
                    "collection": "memory",
                    "_quadkit_memory_generation": "v1",
                },
            ),
            VectorRecord(
                id="numeric",
                vector=[1, 0, 0],
                metadata={
                    "owner_id": "alice",
                    "collection": "memory",
                    "_quadkit_memory_generation": 123,
                },
            ),
            VectorRecord(
                id="missing",
                vector=[1, 0, 0],
                metadata={"owner_id": "alice", "collection": "memory"},
            ),
        ]
        await col.upsert(records)
        # The swapped tokens must not act as an ID/token cross-product.
        assert (
            await col.delete_scoped_versions(
                {
                    "a": "v2",
                    "b": "v1",
                    "foreign": "v1",
                    "numeric": "123",
                    "missing": "v1",
                },
                "alice",
                "memory",
            )
        ).deleted_count == 0
        with pytest.raises(RuntimeError, match="rollback"):  # noqa: PT012 -- verify visibility in transaction
            async with provider.transaction():
                assert (
                    await col.delete_scoped_versions(
                        {"a": "v1", "b": "v2"}, "alice", "memory"
                    )
                ).deleted_count == 2
                assert await observer.fetchval(f'SELECT count(*) FROM "{name}"') == 5
                raise RuntimeError("rollback")
        assert await observer.fetchval(f'SELECT count(*) FROM "{name}"') == 5
        assert (
            await col.delete_scoped_versions(
                {"a": "v1", "b": "wrong"}, "alice", "memory"
            )
        ).deleted_count == 1
        assert {row.id for row in await col.get([r.id for r in records])} == {
            "b",
            "foreign",
            "numeric",
            "missing",
        }
    finally:
        await observer.close()
        await store.delete_collection(name)
        await store.disconnect()
