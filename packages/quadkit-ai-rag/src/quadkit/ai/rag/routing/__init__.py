"""Query routing for RAG systems.

This module provides intelligent query routing to appropriate data sources,
indexes, and retrieval strategies based on query analysis.

Core components:
- QueryAnalyzer: Extract features from queries
- RoutingStrategy: Decision-making logic (rule-based, semantic, LLM, hybrid)
- QueryRouter: Main orchestrator for routing decisions
- DataSource: Registry of available data sources

Example:
    ```python
    from quadkit.ai.rag import (
        QueryRouter,
        QueryAnalyzer,
        RuleBasedRouter,
        DataSource,
        DataSourceType
    )

    # Register data sources
    router = QueryRouter()
    router.register_source(DataSource(
        name="technical_docs",
        type=DataSourceType.VECTOR_STORE,
        description="Technical documentation vector store",
        capabilities=["dense_search", "semantic_search"]
    ))

    # Route query
    decision = await router.route("How do I configure authentication?")
    # Log aggregate metadata only; do not log the query or source names.
    logger.info(
        "Query routed",
        extra={
            "source_count": len(decision.data_sources),
            "strategy": decision.strategy,
            "confidence": decision.confidence,
        },
    )
    ```
"""

from __future__ import annotations

from quadkit.ai.rag.routing.analyzer import QueryAnalyzer
from quadkit.ai.rag.routing.router import QueryRouter, RoutingStatistics

# Strategies
from quadkit.ai.rag.routing.strategies.base import RoutingStrategy
from quadkit.ai.rag.routing.strategies.hybrid import HybridRouter
from quadkit.ai.rag.routing.strategies.llm import LLMRouter
from quadkit.ai.rag.routing.strategies.rule_based import (
    RoutingRule,
    RuleBasedRouter,
)
from quadkit.ai.rag.routing.strategies.semantic import (
    RoutingPattern,
    SemanticRouter,
)
from quadkit.ai.rag.routing.types import (
    DataSource,
    DataSourceType,
    QueryFeatures,
    QueryIntent,
    RoutingDecision,
)

__all__ = [
    "DataSource",
    "DataSourceType",
    "HybridRouter",
    "LLMRouter",
    # Main components
    "QueryAnalyzer",
    "QueryFeatures",
    # Core types
    "QueryIntent",
    "QueryRouter",
    "RoutingDecision",
    "RoutingPattern",
    "RoutingRule",
    "RoutingStatistics",
    # Strategies
    "RoutingStrategy",
    "RuleBasedRouter",
    "SemanticRouter",
]
