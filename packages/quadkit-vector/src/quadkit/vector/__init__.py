"""Quadkit Vector — Vector store backends for the Quadkit Framework."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version
from typing import TYPE_CHECKING, Any

try:
    __version__ = version("quadkit-vector")
except PackageNotFoundError:
    __version__ = "0.0.0"

if TYPE_CHECKING:
    from quadkit.vector.adapters.document_store import DocumentVectorStoreAdapter
    from quadkit.vector.adapters.vector_store import VectorStoreAdapter
    from quadkit.vector.backends.base import BaseVectorCollection, BaseVectorStore
    from quadkit.vector.backends.chroma import ChromaStore
    from quadkit.vector.backends.memory import MemoryVectorStore
    from quadkit.vector.backends.pgvector import PgVectorStore
    from quadkit.vector.backends.pinecone import PineconeStore
    from quadkit.vector.backends.qdrant import QdrantStore
    from quadkit.vector.config import (
        MemoryConfig,
        NamedVectorConfig,
        PgVectorConfig,
        PineconeConfig,
        QdrantConfig,
        VectorConfig,
    )
    from quadkit.vector.di.factories import create_vector_store
    from quadkit.vector.di.provider import VectorProvider
    from quadkit.vector.embedding.cache import EmbeddingCache, InMemoryEmbeddingCache
    from quadkit.vector.embedding.client import OpenAICompatibleEmbeddingClient
    from quadkit.vector.embedding.config import EmbeddingClientConfig
    from quadkit.vector.events import (
        VectorDeletedEvent,
        VectorIndexedEvent,
        VectorSearchedEvent,
    )
    from quadkit.vector.exceptions import (
        CollectionAlreadyExistsError,
        CollectionLimitExceededError,
        CollectionNotFoundError,
        DimensionMismatchError,
        FilterCompilationError,
        VectorConfigError,
        VectorConnectionError,
        VectorDeleteError,
        VectorError,
        VectorSearchError,
        VectorTimeoutError,
        VectorUpsertError,
    )
    from quadkit.vector.module import VectorModule
    from quadkit.vector.search.hybrid import (
        BM25Retriever,
        HybridRetriever,
        HybridSearchConfig,
        RRFReranker,
        create_hybrid_retriever,
    )
    from quadkit.vector.search.reranking import (
        CrossEncoderReranker,
        DiversityReranker,
        RerankerPipeline,
        RerankingConfig,
        RerankingStrategy,
        SimilarityReranker,
        create_reranker,
    )
    from quadkit.vector.testing.mocks import (
        MockVectorStore,
        MockVectorStoreWithErrors,
        MockVectorStoreWithSimilarity,
    )
    from quadkit.vector.types import Embedding

_LAZY_IMPORTS: dict[str, tuple[str, str]] = {
    "BaseVectorCollection": ("quadkit.vector.backends.base", "BaseVectorCollection"),
    "BaseVectorStore": ("quadkit.vector.backends.base", "BaseVectorStore"),
    "BM25Retriever": ("quadkit.vector.search.hybrid", "BM25Retriever"),
    "ChromaStore": ("quadkit.vector.backends.chroma", "ChromaStore"),
    "CollectionAlreadyExistsError": (
        "quadkit.vector.exceptions",
        "CollectionAlreadyExistsError",
    ),
    "CollectionLimitExceededError": (
        "quadkit.vector.exceptions",
        "CollectionLimitExceededError",
    ),
    "CollectionNotFoundError": (
        "quadkit.vector.exceptions",
        "CollectionNotFoundError",
    ),
    "CrossEncoderReranker": (
        "quadkit.vector.search.reranking",
        "CrossEncoderReranker",
    ),
    "DimensionMismatchError": ("quadkit.vector.exceptions", "DimensionMismatchError"),
    "DiversityReranker": ("quadkit.vector.search.reranking", "DiversityReranker"),
    "DocumentVectorStoreAdapter": (
        "quadkit.vector.adapters.document_store",
        "DocumentVectorStoreAdapter",
    ),
    "Embedding": ("quadkit.vector.types", "Embedding"),
    "EmbeddingCache": ("quadkit.vector.embedding.cache", "EmbeddingCache"),
    "EmbeddingClientConfig": (
        "quadkit.vector.embedding.config",
        "EmbeddingClientConfig",
    ),
    "FilterCompilationError": ("quadkit.vector.exceptions", "FilterCompilationError"),
    "HybridRetriever": ("quadkit.vector.search.hybrid", "HybridRetriever"),
    "HybridSearchConfig": ("quadkit.vector.search.hybrid", "HybridSearchConfig"),
    "InMemoryEmbeddingCache": (
        "quadkit.vector.embedding.cache",
        "InMemoryEmbeddingCache",
    ),
    "MemoryConfig": ("quadkit.vector.config", "MemoryConfig"),
    "MemoryVectorStore": ("quadkit.vector.backends.memory", "MemoryVectorStore"),
    "MockVectorStore": ("quadkit.vector.testing.mocks", "MockVectorStore"),
    "MockVectorStoreWithErrors": (
        "quadkit.vector.testing.mocks",
        "MockVectorStoreWithErrors",
    ),
    "MockVectorStoreWithSimilarity": (
        "quadkit.vector.testing.mocks",
        "MockVectorStoreWithSimilarity",
    ),
    "NamedVectorConfig": ("quadkit.vector.config", "NamedVectorConfig"),
    "OpenAICompatibleEmbeddingClient": (
        "quadkit.vector.embedding.client",
        "OpenAICompatibleEmbeddingClient",
    ),
    "PgVectorConfig": ("quadkit.vector.config", "PgVectorConfig"),
    "PgVectorStore": ("quadkit.vector.backends.pgvector", "PgVectorStore"),
    "PineconeConfig": ("quadkit.vector.config", "PineconeConfig"),
    "PineconeStore": ("quadkit.vector.backends.pinecone", "PineconeStore"),
    "QdrantConfig": ("quadkit.vector.config", "QdrantConfig"),
    "QdrantStore": ("quadkit.vector.backends.qdrant", "QdrantStore"),
    "RRFReranker": ("quadkit.vector.search.hybrid", "RRFReranker"),
    "RerankingConfig": ("quadkit.vector.search.reranking", "RerankingConfig"),
    "RerankingStrategy": ("quadkit.vector.search.reranking", "RerankingStrategy"),
    "RerankerPipeline": ("quadkit.vector.search.reranking", "RerankerPipeline"),
    "SimilarityReranker": ("quadkit.vector.search.reranking", "SimilarityReranker"),
    "VectorConfig": ("quadkit.vector.config", "VectorConfig"),
    "VectorConfigError": ("quadkit.vector.exceptions", "VectorConfigError"),
    "VectorConnectionError": ("quadkit.vector.exceptions", "VectorConnectionError"),
    "VectorDeletedEvent": ("quadkit.vector.events", "VectorDeletedEvent"),
    "VectorDeleteError": ("quadkit.vector.exceptions", "VectorDeleteError"),
    "VectorError": ("quadkit.vector.exceptions", "VectorError"),
    "VectorIndexedEvent": ("quadkit.vector.events", "VectorIndexedEvent"),
    "VectorModule": ("quadkit.vector.module", "VectorModule"),
    "VectorProvider": ("quadkit.vector.di.provider", "VectorProvider"),
    "VectorSearchedEvent": ("quadkit.vector.events", "VectorSearchedEvent"),
    "VectorSearchError": ("quadkit.vector.exceptions", "VectorSearchError"),
    "VectorStoreAdapter": (
        "quadkit.vector.adapters.vector_store",
        "VectorStoreAdapter",
    ),
    "VectorTenancyConfig": ("quadkit.vector.config", "VectorTenancyConfig"),
    "VectorTimeoutError": ("quadkit.vector.exceptions", "VectorTimeoutError"),
    "VectorUpsertError": ("quadkit.vector.exceptions", "VectorUpsertError"),
    # Tenancy
    "TemplatedTenantCollectionResolver": (
        "quadkit.vector.tenancy.resolver",
        "TemplatedTenantCollectionResolver",
    ),
    "PineconeNamespaceTenantResolver": (
        "quadkit.vector.tenancy.pinecone_namespace",
        "PineconeNamespaceTenantResolver",
    ),
    "TenantVectorStoreDecorator": (
        "quadkit.vector.tenancy.decorator",
        "TenantVectorStoreDecorator",
    ),
    "create_hybrid_retriever": (
        "quadkit.vector.search.hybrid",
        "create_hybrid_retriever",
    ),
    "create_reranker": ("quadkit.vector.search.reranking", "create_reranker"),
    "create_vector_store": ("quadkit.vector.di.factories", "create_vector_store"),
    # Hooks
    "VectorIndexedHook": ("quadkit.vector.hooks", "VectorIndexedHook"),
    "VectorSearchedHook": ("quadkit.vector.hooks", "VectorSearchedHook"),
}


def __getattr__(name: str) -> Any:
    """Lazy-load symbols on first access."""
    if name in _LAZY_IMPORTS:
        import importlib

        module_path, attr_name = _LAZY_IMPORTS[name]
        module = importlib.import_module(module_path)
        value = getattr(module, attr_name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    """Enumerate available attributes for IDE support."""
    return sorted(set(__all__) | set(_LAZY_IMPORTS.keys()))


__all__ = [
    "BM25Retriever",
    "BaseVectorCollection",
    "BaseVectorStore",
    "ChromaStore",
    "CollectionAlreadyExistsError",
    "CollectionLimitExceededError",
    "CollectionNotFoundError",
    "CrossEncoderReranker",
    "DimensionMismatchError",
    "DiversityReranker",
    "DocumentVectorStoreAdapter",
    "Embedding",
    "EmbeddingCache",
    "EmbeddingClientConfig",
    "FilterCompilationError",
    "HybridRetriever",
    "HybridSearchConfig",
    "InMemoryEmbeddingCache",
    "MemoryConfig",
    "MemoryVectorStore",
    "MockVectorStore",
    "MockVectorStoreWithErrors",
    "MockVectorStoreWithSimilarity",
    "NamedVectorConfig",
    "OpenAICompatibleEmbeddingClient",
    "PgVectorConfig",
    "PgVectorStore",
    "PineconeConfig",
    "PineconeNamespaceTenantResolver",
    "PineconeStore",
    "QdrantConfig",
    "QdrantStore",
    "RRFReranker",
    "RerankerPipeline",
    "RerankingConfig",
    "RerankingStrategy",
    "SimilarityReranker",
    "TemplatedTenantCollectionResolver",
    "TenantVectorStoreDecorator",
    "VectorConfig",
    "VectorConfigError",
    "VectorConnectionError",
    "VectorDeleteError",
    "VectorDeletedEvent",
    "VectorError",
    "VectorIndexedEvent",
    "VectorIndexedHook",
    "VectorModule",
    "VectorProvider",
    "VectorSearchError",
    "VectorSearchedEvent",
    "VectorSearchedHook",
    "VectorStoreAdapter",
    "VectorTenancyConfig",
    "VectorTimeoutError",
    "VectorUpsertError",
    "create_hybrid_retriever",
    "create_reranker",
    "create_vector_store",
]
