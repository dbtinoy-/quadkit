"""quadkit-ai-memory — three-tier AI memory for the Quadkit Framework.

Provides working, episodic, and semantic memory tiers with pluggable
backends, consolidation scheduling, and multi-source retrieval.
"""

from __future__ import annotations

import importlib.metadata
from typing import TYPE_CHECKING

__path__ = __import__("pkgutil").extend_path(__path__, __name__)

from quadkit.ai.memory.constants import __version__ as __version__

if TYPE_CHECKING:
    from quadkit.ai.memory.config import MemoryConfig
    from quadkit.ai.memory.di.provider import MemoryProvider
    from quadkit.ai.memory.hooks import (
        MemoryConsolidatedHook,
        MemoryRetrievedHook,
        MemoryWrittenHook,
    )
    from quadkit.ai.memory.module import MemoryModule
    from quadkit.ai.memory.protocols import (
        ConsolidationStrategyProtocol,
        MemoryIndexProtocol,
    )
    from quadkit.ai.memory.pruning.pruner import DynamicContextPruner
    from quadkit.ai.memory.retrieval.retriever import MemoryRetriever
    from quadkit.ai.memory.working.conversation_buffer import ConversationBuffer

_LAZY_IMPORTS: dict[str, str] = {
    # --- Events ---
    # --- Hooks ---
    "MemoryConsolidatedHook": "quadkit.ai.memory.hooks",
    "MemoryRetrievedHook": "quadkit.ai.memory.hooks",
    "MemoryWrittenHook": "quadkit.ai.memory.hooks",
    # --- Backends ---
    "CacheMemoryBackend": "quadkit.ai.memory.backends.cache",
    "DatabaseMemoryBackend": "quadkit.ai.memory.backends.database",
    "InMemoryMemoryBackend": "quadkit.ai.memory.backends.in_memory",
    "VectorMemoryBackend": "quadkit.ai.memory.backends.vector",
    # --- Config ---
    "ConsolidationConfig": "quadkit.ai.memory.config",
    "EpisodicMemoryConfig": "quadkit.ai.memory.config",
    "MemoryConfig": "quadkit.ai.memory.config",
    "SemanticMemoryConfig": "quadkit.ai.memory.config",
    "WorkingMemoryConfig": "quadkit.ai.memory.config",
    # --- Consolidation ---
    "MemoryConsolidator": "quadkit.ai.memory.consolidation.consolidator",
    "ConsolidationScheduler": "quadkit.ai.memory.consolidation.scheduler",
    "AccessFrequencyStrategy": "quadkit.ai.memory.consolidation.strategies",
    "DeduplicationStrategy": "quadkit.ai.memory.consolidation.strategies",
    "RecencyDecayStrategy": "quadkit.ai.memory.consolidation.strategies",
    # --- DI ---
    "MemoryModule": "quadkit.ai.memory.module",
    "MemoryProvider": "quadkit.ai.memory.di.provider",
    # --- Episodic ---
    "EpisodicCompressor": "quadkit.ai.memory.episodic.compressor",
    "EpisodicMemoryStore": "quadkit.ai.memory.episodic.store",
    # --- Exceptions ---
    "ConsolidationError": "quadkit.ai.memory.exceptions",
    "EmbeddingError": "quadkit.ai.memory.exceptions",
    "FactExtractionError": "quadkit.ai.memory.exceptions",
    "MemoryCapacityError": "quadkit.ai.memory.exceptions",
    "MemoryStoreError": "quadkit.ai.memory.exceptions",
    "MemorySystemError": "quadkit.ai.memory.exceptions",
    # --- Retrieval ---
    "RelevanceRanker": "quadkit.ai.memory.retrieval.ranking",
    "MemoryRetriever": "quadkit.ai.memory.retrieval.retriever",
    # --- Semantic ---
    "EntityExtractor": "quadkit.ai.memory.semantic.entity_extractor",
    "FactStore": "quadkit.ai.memory.semantic.fact_store",
    "SemanticMemoryStore": "quadkit.ai.memory.semantic.store",
    # --- Stores ---
    "BufferMemoryStore": "quadkit.ai.memory.stores.buffer",
    "ConversationMemoryStore": "quadkit.ai.memory.stores.conversation",
    "EntityMemoryStore": "quadkit.ai.memory.stores.entity",
    "SummaryMemoryStore": "quadkit.ai.memory.stores.summary",
    # --- Pruning ---
    "DynamicContextPruner": "quadkit.ai.memory.pruning.pruner",
    "HybridScorerImpl": "quadkit.ai.memory.pruning.scorer",
    "RecencyScorerImpl": "quadkit.ai.memory.pruning.scorer",
    "RelevanceScorerProtocol": "quadkit.ai.memory.pruning.scorer",
    "PruningResult": "quadkit.ai.memory.pruning.types",
    "PruningStrategy": "quadkit.ai.memory.pruning.types",
    # --- Working ---
    "ConversationBuffer": "quadkit.ai.memory.working.conversation_buffer",
    "WorkingMemoryManager": "quadkit.ai.memory.working.manager",
    "TokenBudgetAllocator": "quadkit.ai.memory.working.token_budget",
    # Internal protocols
    "MemoryIndexProtocol": "quadkit.ai.memory.protocols",
    "ConsolidationStrategyProtocol": "quadkit.ai.memory.protocols",
}


def __getattr__(name: str) -> object:
    if name in _LAZY_IMPORTS:
        import importlib

        module = importlib.import_module(_LAZY_IMPORTS[name])
        value = getattr(module, name)
        globals()[name] = value
        return value
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)


def __dir__() -> list[str]:
    return sorted(set(__all__) | set(_LAZY_IMPORTS.keys()))


__all__ = list(_LAZY_IMPORTS.keys())
