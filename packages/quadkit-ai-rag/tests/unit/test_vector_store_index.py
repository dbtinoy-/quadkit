"""Tests for VectorStoreIndex / VectorStoreRetriever.

Brings the RAG index module from 0% coverage and completes its
IndexProtocol conformance (round 80): Result returns, as_retriever,
frozen-dataclass embedding attachment.
"""

from __future__ import annotations

from typing import Any

import pytest

from quadkit.ai.rag.index import VectorStoreIndex, VectorStoreRetriever
from quadkit.contracts.ai.index import IndexProtocol, RAGIndexError
from quadkit.contracts.ai.vector import Document
from quadkit.contracts.data.vector.filters import Filter, MetadataFilter
from quadkit.contracts.data.vector.exceptions import VectorError
from quadkit.result import Err, Ok


class FakeVectorStore:
    def __init__(self) -> None:
        self.documents: list[Document] = []
        self.add_error: Exception | None = None
        self.search_error: Exception | None = None
        self.search_calls: list[dict[str, Any]] = []

    async def add(self, documents: list[Document]) -> Any:
        if self.add_error is not None:
            return Err(VectorError(str(self.add_error)))
        self.documents.extend(documents)
        return Ok([f"id-{i}" for i in range(len(documents))])

    async def delete(self, ids: list[str]) -> Any:
        return Ok(len(ids))

    async def search(
        self,
        query: list[float],
        *,
        top_k: int = 10,
        filters: MetadataFilter | None = None,
        score_threshold: float | None = None,
    ) -> Any:
        if self.search_error is not None:
            return Err(VectorError(str(self.search_error)))
        self.search_calls.append({"query": query, "top_k": top_k, "filters": filters})
        return Ok([f"hit-{i}" for i in range(min(top_k, 3))])


class FakeChunker:
    def __init__(
        self, chunks: list[Any] | None = None, error: Exception | None = None
    ) -> None:
        self._chunks = chunks
        self._error = error

    def chunk(self, text: str, metadata: dict[str, Any] | None = None) -> list[Any]:
        if self._error is not None:
            raise self._error
        if self._chunks is None:
            return [type("C", (), {"text": text, "metadata": {"source": "doc"}})()]
        return self._chunks


class FakeEmbedder:
    def __init__(self, error: Exception | None = None) -> None:
        self._error = error
        self.calls: list[list[str]] = []

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if self._error is not None:
            raise self._error
        self.calls.append(texts)
        # one embedding per text; mismatched length is requested via _n
        n = getattr(self, "_n", len(texts))
        return [[0.1, 0.2] for _ in range(n)]


@pytest.fixture
def parts() -> tuple[FakeVectorStore, FakeChunker, FakeEmbedder]:
    return FakeVectorStore(), FakeChunker(), FakeEmbedder()


@pytest.fixture
def index(parts: tuple[FakeVectorStore, FakeChunker, FakeEmbedder]) -> VectorStoreIndex:
    store, chunker, embedder = parts
    return VectorStoreIndex(
        vector_store=store, chunker=chunker, embedding_client=embedder
    )


# ---------------------------------------------------------------------------
# IndexProtocol conformance
# ---------------------------------------------------------------------------


class TestProtocolConformance:
    def test_is_index_protocol(self, index: VectorStoreIndex) -> None:
        assert isinstance(index, IndexProtocol)

    def test_exports(self) -> None:
        from quadkit.ai.rag import VectorStoreIndex as PkgIndex
        from quadkit.ai.rag import VectorStoreRetriever as PkgRetriever

        assert PkgIndex is VectorStoreIndex
        assert PkgRetriever is VectorStoreRetriever


# ---------------------------------------------------------------------------
# insert
# ---------------------------------------------------------------------------


class TestInsert:
    async def test_insert_ok_and_embeddings_attached(
        self,
        parts: tuple[FakeVectorStore, FakeChunker, FakeEmbedder],
        index: VectorStoreIndex,
    ) -> None:
        store, _, _ = parts
        doc = Document(text="hello world", metadata={"topic": "ai"})

        result = await index.insert([doc])

        assert result.is_ok()
        assert result.unwrap() == ["id-0"]
        # stored chunk carries the embedding and merged metadata
        stored = store.documents[0]
        assert stored.embedding == [0.1, 0.2]
        assert stored.metadata == {"topic": "ai", "source": "doc"}
        # the frozen source document was never mutated
        assert doc.embedding is None

    async def test_insert_empty_list(self, index: VectorStoreIndex) -> None:
        result = await index.insert([])
        assert result.is_ok()
        assert result.unwrap() == []

    async def test_insert_no_chunks(self, parts, index) -> None:
        store, _, _ = parts
        parts[1]._chunks = []
        result = await index.insert([Document(text="x")])
        assert result.is_ok()
        assert result.unwrap() == []
        assert store.documents == []

    async def test_insert_store_error(self, parts, index) -> None:
        parts[0].add_error = VectorError("backend down")
        result = await index.insert([Document(text="x")])
        assert result.is_err()
        assert isinstance(result.unwrap_err(), RAGIndexError)

    async def test_insert_chunker_error(self, parts, index) -> None:
        sentinel = "SENTINEL-sensitive-document-error"
        parts[1]._error = RuntimeError(sentinel)
        result = await index.insert([Document(text="x")])
        assert result.is_err()
        assert sentinel not in str(result.unwrap_err())

    async def test_insert_embedding_count_mismatch_is_error(self, parts, index) -> None:
        parts[2]._n = 0  # fewer embeddings than chunks -> strict zip fails
        result = await index.insert([Document(text="x")])
        assert result.is_err()


# ---------------------------------------------------------------------------
# delete
# ---------------------------------------------------------------------------


class TestDelete:
    async def test_delete_ok(self, index: VectorStoreIndex) -> None:
        result = await index.delete(["a", "b"])
        assert result.is_ok()
        assert result.unwrap() == 2

    async def test_delete_error(self, parts, index) -> None:
        async def failing_delete(ids: list[str]) -> Any:
            return Err(VectorError("nope"))

        parts[0].delete = failing_delete  # type: ignore[method-assign]
        result = await index.delete(["a"])
        assert result.is_err()

    async def test_delete_exception_is_error(self, parts, index) -> None:
        async def raising_delete(ids: list[str]) -> Any:
            raise RuntimeError("boom")

        parts[0].delete = raising_delete  # type: ignore[method-assign]
        result = await index.delete(["a"])
        assert result.is_err()


# ---------------------------------------------------------------------------
# as_retriever / VectorStoreRetriever
# ---------------------------------------------------------------------------


class TestRetriever:
    async def test_retrieve_ok(self, parts, index) -> None:
        store, _, embedder = parts
        retriever = index.as_retriever()
        assert isinstance(retriever, VectorStoreRetriever)

        result = await retriever.retrieve("what is rag?")

        assert result.is_ok()
        assert result.unwrap() == ["hit-0", "hit-1", "hit-2"]
        assert embedder.calls == [["what is rag?"]]
        # the store received the query embedding with the default top_k
        assert store.search_calls[0]["query"] == [0.1, 0.2]
        assert store.search_calls[0]["top_k"] == 10

    async def test_retrieve_top_k_and_filters(self, parts, index) -> None:
        store, _, _ = parts
        retriever = index.as_retriever(top_k=3, filters={"topic": "ai"})

        await retriever.retrieve("q")
        await retriever.retrieve("q", top_k=7)

        assert store.search_calls[0]["top_k"] == 3
        assert store.search_calls[0]["filters"] == Filter.eq("topic", "ai")
        # per-call override wins
        assert store.search_calls[1]["top_k"] == 7

    async def test_retrieve_search_error(self, parts, index) -> None:
        sentinel = "SENTINEL-sensitive-store-error"
        parts[0].search_error = VectorError(sentinel)
        retriever = index.as_retriever()

        result = await retriever.retrieve("q")

        assert result.is_err()
        assert sentinel not in str(result.unwrap_err())

    async def test_retrieve_embed_error(self, parts, index, monkeypatch) -> None:
        from unittest.mock import MagicMock

        import quadkit.ai.rag.index.vector_store_index as index_module

        sentinel = "SENTINEL-sensitive-embedding-error"
        mock_logger = MagicMock()
        monkeypatch.setattr(index_module, "logger", mock_logger)
        parts[2]._error = RuntimeError(sentinel)
        retriever = index.as_retriever()

        result = await retriever.retrieve("private query")

        assert result.is_err()
        assert sentinel not in str(result.unwrap_err())
        mock_logger.error.assert_called_once_with(
            "index_retrieve_embed_failed", error_type="RuntimeError"
        )
        assert sentinel not in str(mock_logger.error.call_args)


@pytest.mark.parametrize("filters,expected", [
    ({}, None),
    ({"a": 1, "b": 2}, Filter.and_(Filter.eq("a", 1), Filter.eq("b", 2))),
    (Filter.gte("count", 3), Filter.gte("count", 3)),
])
async def test_retriever_normalizes_filters_to_canonical_ast(parts, index, filters, expected):
    await index.as_retriever(filters=filters).retrieve("query")
    assert parts[0].search_calls[0]["filters"] == expected
