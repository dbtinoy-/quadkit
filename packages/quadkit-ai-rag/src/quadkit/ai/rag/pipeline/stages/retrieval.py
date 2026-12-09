"""Retrieval stage for fetching relevant context chunks."""

from __future__ import annotations

from quadkit.ai.rag.config import RetrievalConfig
from quadkit.ai.rag.pipeline.types import PipelineContext
from quadkit.ai.rag.synthesis import ContextChunk
from quadkit.logging import (
    get_logger,
)

logger = get_logger(__name__)


class RetrievalStage:
    """Pipeline stage for retrieving relevant context chunks.

    This stage retrieves relevant chunks based on the query,
    using vector search, knowledge graph, or multi-hop reasoning
    as configured.
    """

    def __init__(self, config: RetrievalConfig) -> None:
        """Initialize the retrieval stage.

        Args:
            config: Retrieval configuration
        """
        self.config = config

    @property
    def name(self) -> str:
        """Get stage name."""
        return "retrieval"

    async def process(self, context: PipelineContext) -> PipelineContext:
        """Process the retrieval stage.

        Args:
            context: Pipeline context with query and chunks

        Returns:
            Updated context with retrieved chunks
        """
        if not self.config.enabled:
            logger.info("Retrieval stage disabled, skipping")
            return context

        try:
            logger.info(
                "Starting retrieval",
                extra={
                    "query_length": len(context.query),
                    "available_chunks": len(context.chunks),
                },
            )

            # For now, use a simple mock retrieval
            # In a full implementation, this would use:
            # - Vector store for similarity search
            # - Knowledge graph for entity-based retrieval
            # - Multi-hop reasoning for complex queries

            retrieved_chunks = await self._retrieve_chunks(context)

            context.retrieved_chunks = retrieved_chunks

            logger.info(
                "Retrieval completed",
                extra={
                    "retrieved_count": len(retrieved_chunks),
                },
            )

        except Exception as exc:  # noqa: BLE001 — exception boundary: log error_type, then map to a typed error
            logger.error(
                "rag_retrieval_stage_failed",
                error_type=type(exc).__name__,
            )
            raise

        return context

    async def _retrieve_chunks(
        self,
        context: PipelineContext,
    ) -> list[ContextChunk]:
        """Retrieve relevant chunks based on query.

        Args:
            context: Pipeline context

        Returns:
            List of retrieved context chunks
        """
        # Simple mock retrieval: convert chunks to ContextChunks
        # In a real implementation, this would:
        # 1. Compute query embeddings
        # 2. Search vector store
        # 3. Rank by relevance
        # 4. Apply filtering

        if not context.chunks:
            logger.warning("No chunks available for retrieval")
            # Consistent with the synthesis and quality stages, which
            # surface the same condition as a context warning — a log
            # line alone leaves the pipeline context clean and the
            # gap invisible to callers.
            context.add_warning("No chunks available for retrieval")
            return []

        # Convert to ContextChunks
        retrieved: list[ContextChunk] = []

        for i, chunk in enumerate(context.chunks[: self.config.top_k]):
            md = chunk.metadata or {}
            context_chunk = ContextChunk(
                text=chunk.text,
                source=md.get("source", f"chunk_{i}"),
                # Mock score, descending with rank.  Clamped so
                # ``top_k > 10`` cannot produce a negative score —
                # ContextChunk validates scores into [0, 1] and would
                # raise, turning the stage into a hard failure.
                score=max(0.0, 1.0 - (i * 0.1)),
                metadata=md,
                rank=i,
            )
            retrieved.append(context_chunk)

        return retrieved
