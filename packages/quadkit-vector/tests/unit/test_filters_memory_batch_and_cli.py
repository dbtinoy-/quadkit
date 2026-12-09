"""Tests for vector filter compilers, the in-memory backend branches,
the batch processor, and the CLI surface.

Broker/SDK drivers are optional extras (not installed here) — the Qdrant
compiler is exercised against an injected fake ``qdrant_client`` module.
"""

from __future__ import annotations

import sys
import types
from typing import Any

import pytest

from quadkit.contracts.core.health import HealthStatus
from quadkit.contracts.data.vector.enums import DistanceMetric
from quadkit.contracts.data.vector.filters import (
    FilterOperator,
    LogicalOperator,
    MetadataCondition,
    MetadataConditionGroup,
)
from quadkit.contracts.data.vector.types import (
    CollectionConfig,
    DeleteResult,
    SearchQuery,
    UpsertResult,
    VectorRecord,
)
from quadkit.vector.backends.memory import MemoryVectorStore
from quadkit.vector.backends.pinecone.filters import PineconeFilterCompiler
from quadkit.vector.backends.qdrant.filters import QdrantFilterCompiler
from quadkit.vector.batch.processor import BatchProcessor
from quadkit.vector.exceptions import (
    CollectionAlreadyExistsError,
    CollectionNotFoundError,
    DimensionMismatchError,
    FilterCompilationError,
)


# ── Pinecone filter compiler (pure dicts) ─────────────────────────────────


def test_pinecone_compiles_all_operators() -> None:
    c = PineconeFilterCompiler()
    assert c.compile(MetadataCondition("f", FilterOperator.EQ, 1)) == {"f": {"$eq": 1}}
    assert c.compile(MetadataCondition("f", FilterOperator.NE, 1)) == {"f": {"$ne": 1}}
    assert c.compile(MetadataCondition("f", FilterOperator.GT, 1)) == {"f": {"$gt": 1}}
    assert c.compile(MetadataCondition("f", FilterOperator.GTE, 1)) == {"f": {"$gte": 1}}
    assert c.compile(MetadataCondition("f", FilterOperator.LT, 1)) == {"f": {"$lt": 1}}
    assert c.compile(MetadataCondition("f", FilterOperator.LTE, 1)) == {"f": {"$lte": 1}}
    assert c.compile(MetadataCondition("f", FilterOperator.IN, [1, 2])) == {"f": {"$in": [1, 2]}}
    assert c.compile(MetadataCondition("f", FilterOperator.NOT_IN, [1, 2])) == {"f": {"$nin": [1, 2]}}


def test_pinecone_compiles_groups() -> None:
    c = PineconeFilterCompiler()
    and_group = c.compile(
        MetadataConditionGroup(
            logical_operator=LogicalOperator.AND,
            conditions=(
                MetadataCondition("a", FilterOperator.EQ, 1),
                MetadataCondition("b", FilterOperator.GT, 2),
            ),
        ),
    )
    assert and_group == {"$and": [{"a": {"$eq": 1}}, {"b": {"$gt": 2}}]}

    or_group = c.compile(
        MetadataConditionGroup(
            logical_operator=LogicalOperator.OR,
            conditions=(MetadataCondition("a", FilterOperator.EQ, 1),),
        ),
    )
    assert or_group == {"$or": [{"a": {"$eq": 1}}]}


def test_pinecone_rejects_unsupported_operators() -> None:
    c = PineconeFilterCompiler()
    with pytest.raises(FilterCompilationError, match="exists"):
        c.compile(MetadataCondition("f", FilterOperator.EXISTS, True))
    with pytest.raises(FilterCompilationError, match="contains"):
        c.compile(MetadataCondition("f", FilterOperator.CONTAINS, "x"))


# ── Qdrant filter compiler (fake SDK models) ──────────────────────────────


@pytest.fixture
def fake_qdrant_models(monkeypatch: pytest.MonkeyPatch) -> types.ModuleType:
    models = types.ModuleType("qdrant_client.http.models")

    def _factory(name: str) -> type:
        class _Model:
            def __init__(self, **kw: Any) -> None:
                # Mirror the real qdrant models: unset fields default to None.
                for attr in (
                    "key", "match", "range", "must", "must_not", "should",
                    "value", "any", "text", "gt", "gte", "lt", "lte",
                ):
                    setattr(self, attr, None)
                self.__dict__.update(kw)

        _Model.__name__ = name
        return _Model

    for cls_name in (
        "FieldCondition",
        "MatchValue",
        "MatchAny",
        "MatchText",
        "Range",
        "Filter",
    ):
        setattr(models, cls_name, _factory(cls_name))

    qdrant = types.ModuleType("qdrant_client")
    http = types.ModuleType("qdrant_client.http")
    http.models = models
    qdrant.http = http
    monkeypatch.setitem(sys.modules, "qdrant_client", qdrant)
    monkeypatch.setitem(sys.modules, "qdrant_client.http", http)
    monkeypatch.setitem(sys.modules, "qdrant_client.http.models", models)
    return models


def test_qdrant_compiles_conditions(fake_qdrant_models: types.ModuleType) -> None:
    c = QdrantFilterCompiler()

    eq = c.compile(MetadataCondition("f", FilterOperator.EQ, 1))
    assert eq.key == "f" and eq.match.value == 1

    ne = c.compile(MetadataCondition("f", FilterOperator.NE, 1))
    assert isinstance(ne, fake_qdrant_models.Filter)
    assert ne.must_not[0].match.value == 1

    gt = c.compile(MetadataCondition("f", FilterOperator.GT, 5))
    assert gt.range.gt == 5
    gte = c.compile(MetadataCondition("f", FilterOperator.GTE, 5))
    assert gte.range.gte == 5
    lt = c.compile(MetadataCondition("f", FilterOperator.LT, 5))
    assert lt.range.lt == 5
    lte = c.compile(MetadataCondition("f", FilterOperator.LTE, 5))
    assert lte.range.lte == 5

    in_ = c.compile(MetadataCondition("f", FilterOperator.IN, [1, 2]))
    assert in_.match.any == [1, 2]

    not_in = c.compile(MetadataCondition("f", FilterOperator.NOT_IN, [1, 2]))
    assert not_in.must_not[0].match.any == [1, 2]

    contains = c.compile(MetadataCondition("f", FilterOperator.CONTAINS, "abc"))
    assert contains.match.text == "abc"


def test_qdrant_compiles_groups(fake_qdrant_models: types.ModuleType) -> None:
    c = QdrantFilterCompiler()

    and_f = c.compile(
        MetadataConditionGroup(
            logical_operator=LogicalOperator.AND,
            conditions=(MetadataCondition("a", FilterOperator.EQ, 1),),
        ),
    )
    assert and_f.must and and_f.should is None

    or_f = c.compile(
        MetadataConditionGroup(
            logical_operator=LogicalOperator.OR,
            conditions=(MetadataCondition("a", FilterOperator.EQ, 1),),
        ),
    )
    assert or_f.should and or_f.must is None


def test_qdrant_rejects_unsupported_operator(fake_qdrant_models: types.ModuleType) -> None:
    c = QdrantFilterCompiler()
    with pytest.raises(FilterCompilationError, match="Unsupported operator for Qdrant"):
        c.compile(MetadataCondition("f", FilterOperator.EXISTS, True))


# ── In-memory vector store ────────────────────────────────────────────────


@pytest.fixture
async def store() -> MemoryVectorStore:
    s = MemoryVectorStore()
    await s.connect()
    await s.create_collection(
        CollectionConfig(name="docs", dimension=2, distance_metric=DistanceMetric.COSINE),
    )
    return s


async def test_store_health_lifecycle() -> None:
    s = MemoryVectorStore()
    result = await s.health_check()
    assert result.status is HealthStatus.UNHEALTHY

    await s.connect()
    result = await s.health_check()
    assert result.status is HealthStatus.HEALTHY

    await s.disconnect()
    result = await s.health_check()
    assert result.status is HealthStatus.UNHEALTHY


async def test_store_collection_lifecycle(store: MemoryVectorStore) -> None:
    assert await store.collection_exists("docs")
    with pytest.raises(CollectionAlreadyExistsError):
        await store.create_collection(CollectionConfig(name="docs", dimension=2))
    with pytest.raises(CollectionNotFoundError):
        await store.get_collection("missing")
    with pytest.raises(CollectionNotFoundError):
        await store.delete_collection("missing")

    await store.delete_collection("docs")
    assert not await store.collection_exists("docs")

    infos = await store.list_collections()
    assert infos == []


async def test_store_add_texts_errors(store: MemoryVectorStore) -> None:
    with pytest.raises(CollectionNotFoundError):
        await store.add_texts(
            texts=["t"], embeddings=[[1.0, 0.0]], collection_name="missing",
        )
    with pytest.raises(ValueError, match="embeddings"):
        await store.add_texts(texts=["t"], collection_name="docs")


async def test_store_upsert_dimension_mismatch(store: MemoryVectorStore) -> None:
    col = await store.get_collection("docs")
    with pytest.raises(DimensionMismatchError):
        await col.upsert([VectorRecord(id="x", vector=[1.0], metadata={}, content="")])


async def test_store_search_metrics_and_flags(store: MemoryVectorStore) -> None:
    col = await store.get_collection("docs")
    await col.upsert(
        [
            VectorRecord(id="a", vector=[1.0, 0.0], metadata={"kind": "x"}, content="A"),
            VectorRecord(id="b", vector=[0.0, 1.0], metadata={"kind": "y"}, content="B"),
        ],
    )

    results = await col.search(SearchQuery(vector=[1.0, 0.0], top_k=10))
    assert [r.id for r in results] == ["a", "b"]
    assert results[0].score == pytest.approx(1.0)
    assert results[0].metadata == {"kind": "x"}
    assert results[0].vector is None  # include_vectors defaults False

    # include_vectors + include_metadata off.
    flags = await col.search(
        SearchQuery(vector=[1.0, 0.0], include_vectors=True, include_metadata=False),
    )
    assert flags[0].vector == [1.0, 0.0]
    assert flags[0].metadata == {}

    # min_score filter.
    top_only = await col.search(SearchQuery(vector=[1.0, 0.0], min_score=0.99))
    assert [r.id for r in top_only] == ["a"]

    # Wrong query dimension.
    with pytest.raises(DimensionMismatchError):
        await col.search(SearchQuery(vector=[1.0], top_k=1))

    # top_k truncation.
    truncated = await col.search(SearchQuery(vector=[1.0, 0.0], top_k=1))
    assert len(truncated) == 1


async def test_store_search_filters(store: MemoryVectorStore) -> None:
    col = await store.get_collection("docs")
    await col.upsert(
        [
            VectorRecord(id="a", vector=[1.0, 0.0], metadata={"kind": "x", "n": 1}, content=""),
            VectorRecord(id="b", vector=[0.9, 0.1], metadata={"kind": "y", "n": 5}, content=""),
            VectorRecord(id="c", vector=[0.5, 0.5], metadata={"n": 9}, content=""),
        ],
    )

    eq = await col.search(SearchQuery(vector=[1.0, 0.0], filter=MetadataCondition("kind", FilterOperator.EQ, "x")))
    assert [r.id for r in eq] == ["a"]

    contains = await col.search(
        SearchQuery(vector=[1.0, 0.0], filter=MetadataCondition("kind", FilterOperator.CONTAINS, "y")),
    )
    assert [r.id for r in contains] == ["b"]

    exists_false = await col.search(
        SearchQuery(vector=[1.0, 0.0], filter=MetadataCondition("kind", FilterOperator.EXISTS, False)),
    )
    assert [r.id for r in exists_false] == ["c"]

    or_group = await col.search(
        SearchQuery(
            vector=[1.0, 0.0],
            filter=MetadataConditionGroup(
                logical_operator=LogicalOperator.OR,
                conditions=(
                    MetadataCondition("kind", FilterOperator.EQ, "x"),
                    MetadataCondition("n", FilterOperator.GT, 4),
                ),
            ),
        ),
    )
    assert {r.id for r in or_group} == {"a", "b", "c"}

    and_group = await col.search(
        SearchQuery(
            vector=[1.0, 0.0],
            filter=MetadataConditionGroup(
                logical_operator=LogicalOperator.AND,
                conditions=(
                    MetadataCondition("kind", FilterOperator.EQ, "x"),
                    MetadataCondition("n", FilterOperator.LTE, 2),
                ),
            ),
        ),
    )
    assert [r.id for r in and_group] == ["a"]

    # Missing field fails the condition.
    none = await col.search(
        SearchQuery(vector=[1.0, 0.0], filter=MetadataCondition("absent", FilterOperator.EQ, 1)),
    )
    assert none == []


async def test_store_euclidean_and_dot_metrics() -> None:
    s = MemoryVectorStore()
    await s.connect()
    await s.create_collection(
        CollectionConfig(name="eu", dimension=2, distance_metric=DistanceMetric.EUCLIDEAN),
    )
    col = await s.get_collection("eu")
    await col.upsert(
        [
            VectorRecord(id="near", vector=[1.0, 0.0], metadata={}, content=""),
            VectorRecord(id="far", vector=[3.0, 4.0], metadata={}, content=""),
        ],
    )
    results = await col.search(SearchQuery(vector=[1.0, 0.0]))
    assert [r.id for r in results] == ["near", "far"]
    assert results[0].score == pytest.approx(1.0)
    # distance([1,0],[3,4]) = sqrt(20) → 1 / (1 + sqrt(20))
    assert results[1].score == pytest.approx(1.0 / (1.0 + 20.0**0.5))

    s2 = MemoryVectorStore()
    await s2.connect()
    await s2.create_collection(
        CollectionConfig(name="dot", dimension=2, distance_metric=DistanceMetric.DOT_PRODUCT),
    )
    col2 = await s2.get_collection("dot")
    await col2.upsert(
        [
            VectorRecord(id="p", vector=[1.0, 2.0], metadata={}, content=""),
            VectorRecord(id="q", vector=[3.0, -1.0], metadata={}, content=""),
        ],
    )
    results2 = await col2.search(SearchQuery(vector=[1.0, 0.0]))
    scores = {r.id: r.score for r in results2}
    assert scores["p"] == pytest.approx(1.0)
    assert scores["q"] == pytest.approx(3.0)


async def test_store_delete_and_update_metadata(store: MemoryVectorStore) -> None:
    col = await store.get_collection("docs")
    await col.upsert(
        [VectorRecord(id="a", vector=[1.0, 0.0], metadata={"k": "v"}, content="A")],
    )

    missing: DeleteResult = await col.delete(["ghost"])
    assert missing.deleted_count == 0

    deleted: DeleteResult = await col.delete(["a"])
    assert deleted.deleted_count == 1
    assert await col.count() == 0

    await col.upsert([VectorRecord(id="a", vector=[1.0, 0.0], metadata={"k": "v"}, content="A")])
    assert await col.update_metadata("nope", {"x": 1}) is False
    assert await col.update_metadata("a", {"x": 1}) is True
    reloaded = await col.search(SearchQuery(vector=[1.0, 0.0]))
    assert reloaded[0].metadata == {"k": "v", "x": 1}


# ── Batch processor ───────────────────────────────────────────────────────


class _FakeCollection:
    def __init__(self) -> None:
        self.upserts: list[list[VectorRecord]] = []
        self.deletes: list[list[str]] = []
        self.active = 0
        self.max_active = 0

    async def upsert(self, records: list[VectorRecord]) -> UpsertResult:
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        self.upserts.append(records)
        result = UpsertResult(upserted_count=len(records))
        self.active -= 1
        return result

    async def delete(self, ids: list[str]) -> DeleteResult:
        self.deletes.append(ids)
        return DeleteResult(deleted_count=len(ids))


async def test_batch_processor_chunks_and_concurrency() -> None:
    collection = _FakeCollection()
    processor = BatchProcessor(batch_size=3, max_concurrency=2)
    records = [VectorRecord(id=str(i), vector=[1.0], metadata={}, content="") for i in range(7)]

    results = await processor.upsert_batches(collection, records)

    assert len(results) == 3
    assert [len(b) for b in collection.upserts] == [3, 3, 1]
    assert collection.max_active <= 2

    deleted = await processor.delete_batches(collection, [f"id{i}" for i in range(5)])
    assert [len(b) for b in collection.deletes] == [3, 2]
    assert len(deleted) == 2


async def test_batch_processor_empty_input() -> None:
    collection = _FakeCollection()
    processor = BatchProcessor()
    assert await processor.upsert_batches(collection, []) == []
    assert await processor.delete_batches(collection, []) == []


# ── CLI ───────────────────────────────────────────────────────────────────


def test_cli_doctor_check(monkeypatch: pytest.MonkeyPatch) -> None:
    from quadkit.vector.cli.doctor import check_vector_configured

    monkeypatch.delenv("VECTOR_BACKEND", raising=False)
    monkeypatch.delenv("VECTOR_STORE_BACKEND", raising=False)
    assert check_vector_configured()["status"] == "warning"

    monkeypatch.setenv("VECTOR_BACKEND", "qdrant")
    assert check_vector_configured() == {
        "status": "ok",
        "message": "Vector backend configured: qdrant",
    }

    monkeypatch.delenv("VECTOR_BACKEND")
    monkeypatch.setenv("VECTOR_STORE_BACKEND", "pinecone")
    assert check_vector_configured()["status"] == "ok"


async def test_cli_health_check_placeholder() -> None:
    from quadkit.vector.cli.checks import check_vector_store

    result = await check_vector_store(None)  # type: ignore[arg-type]
    assert result["status"] == "ok"
    assert "not yet implemented" in str(result["message"])


def test_cli_contributor_surfaces() -> None:
    from quadkit.vector.cli.contributor import VectorCliContributor

    c = VectorCliContributor()
    assert c.contributor_id == "vector"
    assert c.get_shell_context() == []
    assert c.get_hooks() == []

    commands = c.get_commands()
    assert [x.name for x in commands] == ["vector"]
    assert commands[0].app_factory_path == "quadkit.vector.cli.commands:create_vector_app"

    assert [h.name for h in c.get_health_checks()] == ["vector_store_connection"]
    assert [d.name for d in c.get_doctor_checks()] == ["vector_backend_configured"]
    assert len(c.get_generators()) >= 1


def test_cli_commands_app_structure() -> None:
    from quadkit.vector.cli.commands import create_vector_app

    app = create_vector_app()
    assert {r.name for r in app.registered_commands} == {"status"}

    # The nested `collections` typer app must be reachable.
    sub = app.registered_groups
    assert any(g.typer_instance is not None for g in sub)
