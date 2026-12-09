"""Cross-package scenario: RAG ingest → retrieve → synthesize loop.

Runs the real RAG stack end to end:

* ``VectorStoreIndex.insert`` — real fixed-size chunking, real
  embedding round trip (deterministic hash embedder standing in for a
  hosted embedding endpoint), persistence into an in-memory
  ``DocumentVectorStoreProtocol`` with cosine search,
* ``VectorStoreIndex.as_retriever`` → similarity search returning the
  canonical ``RAGSearchResult`` nodes,
* ``RetrieverQueryEngine`` — citation building over canonical search
  results (regression surface for the ``.content``/``.text`` node
  shape bug), ``DirectSynthesizer`` concatenation answers,
* ``AbstractiveSynthesizer`` — LLM synthesis over retrieved context
  through the real ``GeminiClient`` against the scripted upstream.
"""

from __future__ import annotations

from dataclasses import replace
import math
import re
from typing import Any
from uuid import uuid4
import zlib

from aiohttp import web
import pytest

from quadkit.ai.llm.clients.gemini import GeminiClient
from quadkit.ai.llm.config import ClientConfig
from quadkit.ai.rag.chunking.strategies.fixed_size import FixedSizeChunker
from quadkit.ai.rag.index.vector_store_index import VectorStoreIndex
from quadkit.ai.rag.query_engine.retriever_query_engine import RetrieverQueryEngine
from quadkit.ai.rag.synthesis.synthesizers.abstractive import AbstractiveSynthesizer
from quadkit.ai.rag.synthesis.synthesizers.direct import DirectSynthesizer
from quadkit.contracts.ai.index import QueryEngineResponse
from quadkit.contracts.ai.vector import (
    Document,
    RAGSearchResult,
)
from quadkit.contracts.core.health import HealthCheckResult, HealthStatus
from quadkit.contracts.core.result import Err, Ok
from quadkit.contracts.data.vector.filters import (
    FilterOperator,
    MetadataCondition,
    MetadataConditionGroup,
)
from quadkit.contracts.data.types import LogicalOperator

DIMENSIONS = 64

FRAMEWORK_DOC = (
    "The Quadkit framework provides a modular core with registries, "
    "typed results, and dependency injection for every package."
)
COFFEE_DOC = (
    "The espresso machine brews coffee using a nine bar pump and a "
    "fifty four millimeter portafilter with fine grind control."
)
ABSTRACTIVE_ANSWER = "The Quadkit framework organizes packages with registries and typed results."


# --------------------------------------------------------------------------
# deterministic hash embedder (stands in for a hosted embedding endpoint)
# --------------------------------------------------------------------------


def _embed_text(text: str) -> list[float]:
    tokens = re.findall(r"[a-z0-9']+", text.lower())
    vector = [0.0] * DIMENSIONS
    for token in tokens:
        vector[zlib.crc32(token.encode("utf-8")) % DIMENSIONS] += 1.0
    norm = math.sqrt(sum(value * value for value in vector))
    return [value / norm for value in vector] if norm else vector


class _HashEmbedder:
    """Deterministic bag-of-words embedder satisfying the contract."""

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [_embed_text(text) for text in texts]

    async def health_check(self, timeout: float = 5.0) -> HealthCheckResult:
        return HealthCheckResult(
            component="hash-embedder", status=HealthStatus.HEALTHY
        )

    async def close(self) -> None:
        return None


# --------------------------------------------------------------------------
# in-memory cosine vector store (DocumentVectorStoreProtocol)
# --------------------------------------------------------------------------


def _cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


def _metadata_matches(filters: Any, metadata: dict[str, Any]) -> bool:
    """Evaluate a canonical MetadataFilter against one document's metadata."""
    if filters is None:
        return True
    if isinstance(filters, MetadataConditionGroup):
        results = (_metadata_matches(c, metadata) for c in filters.conditions)
        if filters.logical_operator == LogicalOperator.OR:
            return any(results)
        return all(results)
    if isinstance(filters, MetadataCondition):
        actual = metadata.get(filters.field)
        operator = filters.operator
        if operator == FilterOperator.EQ:
            return actual == filters.value
        if operator == FilterOperator.NE:
            return actual != filters.value
        if operator == FilterOperator.IN:
            return actual in filters.value
        if operator == FilterOperator.NOT_IN:
            return actual not in filters.value
        if operator == FilterOperator.CONTAINS:
            return isinstance(actual, str) and str(filters.value) in actual
        if operator == FilterOperator.EXISTS:
            return (filters.field in metadata) is bool(filters.value)
        raise AssertionError(f"unsupported operator in test fake: {operator}")
    raise AssertionError(f"unsupported filter type in test fake: {type(filters)}")


class _InMemoryVectorStore:
    """In-memory document vector store with cosine similarity search."""

    def __init__(self, embedder: _HashEmbedder) -> None:
        self._embedder = embedder
        self._docs: dict[str, Document] = {}

    async def add(self, documents: list[Document]) -> Any:
        ids: list[str] = []
        for doc in documents:
            doc_id = doc.id or f"doc-{uuid4().hex[:8]}"
            self._docs[doc_id] = replace(doc, id=doc_id) if doc.id is None else doc
            ids.append(doc_id)
        return Ok(ids)

    async def batch_upsert(self, documents: list[Document], batch_size: int = 100) -> Any:
        result = await self.add(documents)
        if result.is_err():
            return Err(result.unwrap_err())
        return Ok(len(documents))

    async def search(
        self,
        query: list[float],
        *,
        top_k: int = 10,
        filters: dict[str, Any] | None = None,
        score_threshold: float | None = None,
    ) -> Any:
        scored: list[tuple[float, Document]] = []
        for doc in self._docs.values():
            if not _metadata_matches(filters, doc.metadata):
                continue
            if doc.embedding is None:
                continue
            score = _cosine(query, doc.embedding)
            if score_threshold is not None and score < score_threshold:
                continue
            scored.append((score, doc))
        scored.sort(key=lambda item: item[0], reverse=True)
        return Ok(
            [
                RAGSearchResult(
                    document=doc,
                    score=score,
                    rank=rank,
                    metadata=dict(doc.metadata),
                )
                for rank, (score, doc) in enumerate(scored[:top_k], start=1)
            ]
        )

    async def search_text(
        self,
        query: str,
        *,
        top_k: int = 10,
        filters: dict[str, Any] | None = None,
    ) -> Any:
        vectors = await self._embedder.embed([query])
        return await self.search(vectors[0], top_k=top_k, filters=filters)

    async def delete(self, ids: list[str]) -> Any:
        count = sum(1 for doc_id in ids if self._docs.pop(doc_id, None) is not None)
        return Ok(count)

    async def health_check(self, timeout: float = 5.0) -> HealthCheckResult:
        return HealthCheckResult(
            component="in-memory-vector-store", status=HealthStatus.HEALTHY
        )


# --------------------------------------------------------------------------
# fixtures
# --------------------------------------------------------------------------


@pytest.fixture
def embedder() -> _HashEmbedder:
    return _HashEmbedder()


@pytest.fixture
def store(embedder: _HashEmbedder) -> _InMemoryVectorStore:
    return _InMemoryVectorStore(embedder)


@pytest.fixture
def index(store: _InMemoryVectorStore, embedder: _HashEmbedder) -> VectorStoreIndex:
    return VectorStoreIndex(
        vector_store=store,
        chunker=FixedSizeChunker(chunk_size=80, overlap=10),
        embedding_client=embedder,
    )


@pytest.fixture
async def fake_gemini():
    async def generate_content(request: web.Request) -> web.Response:
        return web.json_response(
            {
                "candidates": [
                    {
                        "content": {"role": "model", "parts": [{"text": ABSTRACTIVE_ANSWER}]},
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 30,
                    "candidatesTokenCount": 12,
                    "totalTokenCount": 42,
                },
            }
        )

    app = web.Application()
    app.router.add_post("/v1beta/models/{model}:generateContent", generate_content)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # noqa: SLF001
    yield f"http://127.0.0.1:{port}"
    await runner.cleanup()


# --------------------------------------------------------------------------
# scenarios
# --------------------------------------------------------------------------


@pytest.mark.scenario
async def test_rag_ingest_retrieve_synthesize_round_trip(index: VectorStoreIndex) -> None:
    """Ingest, retrieve the right topic, and synthesize an answer."""
    inserted = await index.insert(
        [
            Document(text=FRAMEWORK_DOC, metadata={"topic": "framework"}),
            Document(text=COFFEE_DOC, metadata={"topic": "coffee"}),
        ]
    )
    assert inserted.is_ok(), str(inserted.unwrap_err())
    assert len(inserted.unwrap()) >= 2

    retriever = index.as_retriever(top_k=2)
    hits = await retriever.retrieve("How does the Quadkit framework organize packages?")
    assert hits.is_ok(), str(hits.unwrap_err())
    results = hits.unwrap()
    assert results, "retrieval must return at least one hit"
    assert "Quadkit" in results[0].text
    assert results[0].score > 0

    engine = RetrieverQueryEngine(retriever=retriever, synthesizer=DirectSynthesizer())
    response = await engine.query(
        "How does the Quadkit framework organize packages?", top_k=1
    )
    assert isinstance(response, QueryEngineResponse)
    assert "Quadkit" in response.answer
    assert "espresso" not in response.answer
    # citations are built over the canonical RAGSearchResult nodes
    assert response.citations, "citations must be populated"
    assert response.citations[0].node_id
    assert "Quadkit" in response.citations[0].text


@pytest.mark.scenario
async def test_rag_retrieval_filters_and_delete(index: VectorStoreIndex, store: _InMemoryVectorStore) -> None:
    """Metadata filters narrow search; delete removes stored chunks."""
    await index.insert(
        [
            Document(text=FRAMEWORK_DOC, metadata={"topic": "framework"}),
            Document(text=COFFEE_DOC, metadata={"topic": "coffee"}),
        ]
    )

    retriever = index.as_retriever(top_k=5, filters={"topic": "coffee"})
    hits = await retriever.retrieve("coffee brewing")
    assert hits.is_ok()
    results = hits.unwrap()
    assert results
    assert all(
        result.document.metadata.get("topic") == "coffee" for result in results
    )
    assert any("espresso" in result.text for result in results)

    all_hits = await store.search_text("framework coffee", top_k=10)
    assert all_hits.is_ok()
    ids = [result.document.id for result in all_hits.unwrap()]
    deleted = await index.delete(ids)
    assert deleted.is_ok()
    assert deleted.unwrap() == len(ids)

    after = await store.search_text("framework", top_k=10)
    assert after.is_ok()
    assert after.unwrap() == []


@pytest.mark.scenario
async def test_rag_abstractive_synthesis_over_real_llm_client(
    index: VectorStoreIndex, fake_gemini: str
) -> None:
    """Retrieved context is synthesized by a real LLM client round trip."""
    await index.insert([Document(text=FRAMEWORK_DOC)])
    retriever = index.as_retriever(top_k=2)

    client = GeminiClient(
        ClientConfig(
            provider="gemini",
            model="gemini-rag",
            api_key="test-key",
            api_base=fake_gemini,
            timeout=15.0,
        )
    )
    synthesizer = AbstractiveSynthesizer(client)
    engine = RetrieverQueryEngine(retriever=retriever, synthesizer=synthesizer)
    response = await engine.query("How does the Quadkit framework organize packages?")
    await client.close()

    assert isinstance(response, QueryEngineResponse)
    assert response.answer == ABSTRACTIVE_ANSWER
    assert response.source_nodes
