"""RAG (Retrieval-Augmented Generation) module.

Root ``__init__.py`` exposes only the core pipeline API.
All specialised symbols remain importable from their subpackage paths, e.g.::

    from quadkit.ai.rag.evaluation import HallucinationDetector
    from quadkit.ai.rag.chunking import SemanticChunker
    from quadkit.ai.rag.hyde import SingleHyDEGenerator
"""

from __future__ import annotations

import importlib.metadata
from typing import TYPE_CHECKING, Any

__path__ = __import__("pkgutil").extend_path(__path__, __name__)

from quadkit.ai.rag.constants import __version__ as __version__

_LAZY_IMPORTS = {
    # DI Provider
    "RAGModule": "quadkit.ai.rag.module",
    "RAGProvider": "quadkit.ai.rag.di.provider",
    # Events
    # Hooks
    "RAGAnswerSynthesizedHook": "quadkit.ai.rag.hooks",
    "RAGDocumentsRetrievedHook": "quadkit.ai.rag.hooks",
    "RAGPipelineStartedHook": "quadkit.ai.rag.hooks",
    # Core types
    "Chunk": "quadkit.ai.rag.types",
    "Context": "quadkit.ai.rag.types",
    "RAGError": "quadkit.ai.rag.types",
    # Pipeline
    "RAGPipeline": "quadkit.ai.rag.pipeline",
    "PipelineBuilder": "quadkit.ai.rag.pipeline.builder",
    # Config
    "RAGConfig": "quadkit.ai.rag.config",
    "RAGTenancyConfig": "quadkit.ai.rag.config",
    "PipelineConfig": "quadkit.ai.rag.config",
    "IngestionConfig": "quadkit.ai.rag.config",
    "RetrievalConfig": "quadkit.ai.rag.config",
    "SynthesisConfig": "quadkit.ai.rag.config",
    # Chunking — factory + primary types only
    "ChunkingConfig": "quadkit.ai.rag.chunking",
    "create_chunker": "quadkit.ai.rag.chunking",
    # Index
    "VectorStoreIndex": "quadkit.ai.rag.index.vector_store_index",
    "VectorStoreRetriever": "quadkit.ai.rag.index.vector_store_index",
    # Cache
    "RAGCache": "quadkit.ai.rag.cache",
    # Tenancy
    "TenantScopedRAGPipeline": "quadkit.ai.rag.tenancy",
    # Strategy registries
    "RerankingStrategyRegistry": "quadkit.ai.rag.reranking.strategy_registry",
    "RetrievalStrategyRegistry": "quadkit.ai.rag.retrieval.strategy_registry",
    # Types
    "RerankResult": "quadkit.ai.rag.reranking.types",
    # Contracts re-exports
    "ChunkerProtocol": "quadkit.contracts.ai.vector",
}

if TYPE_CHECKING:
    from quadkit.ai.rag.cache.manager import RAGCache
    from quadkit.ai.rag.chunking import (
        ChunkingConfig,
        create_chunker,
    )
    from quadkit.ai.rag.config import (
        IngestionConfig,
        PipelineConfig,
        RAGConfig,
        RAGTenancyConfig,
        RetrievalConfig,
        SynthesisConfig,
    )
    from quadkit.ai.rag.di.provider import RAGProvider
    from quadkit.ai.rag.hooks import (
        RAGAnswerSynthesizedHook,
        RAGDocumentsRetrievedHook,
        RAGPipelineStartedHook,
    )
    from quadkit.ai.rag.index.vector_store_index import (
        VectorStoreIndex,
        VectorStoreRetriever,
    )
    from quadkit.ai.rag.pipeline import RAGPipeline
    from quadkit.ai.rag.pipeline.builder import PipelineBuilder
    from quadkit.ai.rag.reranking.strategy_registry import (
        RerankingStrategyRegistry,
    )
    from quadkit.ai.rag.reranking.types import RerankResult
    from quadkit.ai.rag.retrieval.strategy_registry import (
        RetrievalStrategyRegistry,
    )
    from quadkit.ai.rag.tenancy import TenantScopedRAGPipeline
    from quadkit.ai.rag.types import (
        Chunk,
        Context,
        RAGError,
    )
    from quadkit.contracts.ai.vector import ChunkerProtocol


def __getattr__(name: str) -> Any:
    if name in _LAZY_IMPORTS:
        import importlib

        module = importlib.import_module(_LAZY_IMPORTS[name])
        value = getattr(module, name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__} has no attribute {name}")


def __dir__() -> list[str]:
    return __all__


__all__ = [
    "Chunk",
    "ChunkerProtocol",
    "ChunkingConfig",
    "Context",
    "IngestionConfig",
    "PipelineBuilder",
    "PipelineConfig",
    "RAGAnswerSynthesizedHook",
    "RAGCache",
    "RAGConfig",
    "RAGDocumentsRetrievedHook",
    "RAGError",
    "RAGModule",
    "RAGPipeline",
    "RAGPipelineStartedHook",
    "RAGProvider",
    "RAGTenancyConfig",
    "RerankResult",
    "RerankingStrategyRegistry",
    "RetrievalConfig",
    "RetrievalStrategyRegistry",
    "SynthesisConfig",
    "TenantScopedRAGPipeline",
    "create_chunker",
]
