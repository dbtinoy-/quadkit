"""Utility functions for HyDE."""

from __future__ import annotations

from typing import Any, cast

from quadkit.ai.rag.hyde.protocols import EmbeddingClientProtocol
from quadkit.ai.rag.hyde.types import HyDEResult, HyDEStrategy
from quadkit.contracts.ai.llm import LLMClientProtocol


# Convenience function
async def generate_hyde(
    query: str,
    llm_client: LLMClientProtocol,
    embedding_client: EmbeddingClientProtocol | None = None,
    strategy: HyDEStrategy = HyDEStrategy.SINGLE,
    num_documents: int | None = None,
    **kwargs: Any,
) -> HyDEResult:
    """Generate hypothetical documents for query.

    Args:
        query: User query
        llm_client: Client for generating hypothetical documents
        embedding_client: Optional client for generating embeddings
        strategy: HyDE strategy to use
        num_documents: Number of documents to generate
        **kwargs: Additional parameters

    Returns:
        HyDE result

    Raises:
        ValueError: If strategy is unknown or required client missing
    """
    from quadkit.ai.rag.hyde.strategy_registry import HyDEStrategyRegistry

    registry = HyDEStrategyRegistry.with_defaults()
    return cast(
        "HyDEResult",
        await registry.generate(
            strategy,
            llm_client,
            cast("Any", embedding_client),
            query,
            num_documents if num_documents is not None else 1,
            kwargs,
        ),
    )
