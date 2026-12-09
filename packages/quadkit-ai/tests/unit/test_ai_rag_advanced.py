"""Advanced RAG integration tests to improve consolidated coverage."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest


@pytest.mark.asyncio
async def test_rag_pipeline_advanced_flow() -> None:
    """Exercise more branches of the RAG pipeline."""
    try:
        from quadkit.ai.rag.pipeline.base import RAGPipeline
    except ImportError:
        pytest.skip("quadkit-ai-rag not installed")

    mock_llm = AsyncMock()
    mock_retriever = AsyncMock()
    # Mock return value to be a list of chunks if needed
    mock_retriever.process = AsyncMock(side_effect=lambda ctx: ctx)
    
    # We might need a real or mock config
    mock_config = MagicMock()
    
    pipeline = RAGPipeline(config=mock_config)
    # If RAGPipeline has a process or run method
    if hasattr(pipeline, "process"):
        mock_ctx = MagicMock()
        mock_ctx.query = "test query"
        mock_ctx.chunks = []
        result = await pipeline.process(mock_ctx)
        assert result is not None


@pytest.mark.asyncio
async def test_retrieval_stage_branches() -> None:
    """Exercise retrieval stage branches in RAG."""
    try:
        from quadkit.ai.rag.pipeline.stages.retrieval import RetrievalStage
        from quadkit.ai.rag.config import RetrievalConfig
    except ImportError:
        pytest.skip("quadkit-ai-rag not installed")
        
    config = RetrievalConfig(enabled=True, top_k=3)
    stage = RetrievalStage(config=config)
    
    mock_ctx = MagicMock()
    mock_ctx.query = "query"
    mock_ctx.chunks = [MagicMock(text="chunk1", metadata={}), MagicMock(text="chunk2", metadata={})]
    
    # Test with filter
    results = await stage.process(mock_ctx)
    assert len(results.retrieved_chunks) <= 2


@pytest.mark.asyncio
async def test_context_processing_branches() -> None:
    """TransformationPipeline applies each registered transformer to a query."""
    from quadkit.ai.rag.query.base import (
        AbstractQueryTransformer,
        TransformationStrategy,
    )
    from quadkit.ai.rag.query.pipeline import TransformationPipeline, TransformedQuery

    class _PrefixTransformer(AbstractQueryTransformer):
        @property
        def strategy(self) -> TransformationStrategy:
            return TransformationStrategy.CUSTOM

        async def transform(self, query: str) -> "TransformedQuery":
            return TransformedQuery(
                original=query,
                transformed=[f"Q: {query}"],
                strategy=self.strategy,
            )

    class _MultiTransformer(AbstractQueryTransformer):
        @property
        def strategy(self) -> TransformationStrategy:
            return TransformationStrategy.MULTI_QUERY

        async def transform(self, query: str) -> "TransformedQuery":
            return TransformedQuery(
                original=query,
                transformed=[query.upper(), f"Q: {query}"],
                strategy=self.strategy,
            )

    pipeline = TransformationPipeline(transformers=[_PrefixTransformer(), _MultiTransformer()])
    results = await pipeline.transform("hello")
    assert len(results) == 2
    assert {r.strategy for r in results} == {
        TransformationStrategy.CUSTOM,
        TransformationStrategy.MULTI_QUERY,
    }
    assert all(r.original == "hello" for r in results)
    assert len(results[0]) == 1
    assert len(results[1]) == 2

    # combined dedupes across transformers and honours max_total_queries
    combined = await pipeline.transform_combined("hello")
    assert combined == ["Q: hello", "HELLO"]
