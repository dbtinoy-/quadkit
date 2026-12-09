"""RetrieverQueryEngine - Query engine using retriever + postprocessors + synthesizer."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from quadkit.contracts.ai.index import (
    Citation,
    QueryEngineError,
    QueryEngineResponse,
)
from quadkit.logging import (
    get_logger,
)

logger = get_logger(__name__)


class RetrieverQueryEngine:
    """Query engine using retriever, postprocessors, and synthesizer.

    Combines retrieval, node postprocessing, and response synthesis into
    a single query interface.

    Example:
        >>> engine = RetrieverQueryEngine(
        ...     retriever=retriever,
        ...     postprocessors=[reranker, deduplicator],
        ...     synthesizer=synthesizer,
        ... )
        >>> result = await engine.query("What is Quadkit?")
    """

    def __init__(
        self,
        retriever: Any,
        postprocessors: list[Any] | None = None,
        synthesizer: Any | None = None,
    ) -> None:
        """Initialize RetrieverQueryEngine.

        Args:
            retriever: The retriever for fetching relevant documents.
            postprocessors: Optional list of postprocessors to apply to retrieved nodes.
            synthesizer: Optional synthesizer for generating responses.
        """
        self._retriever = retriever
        self._postprocessors = postprocessors or []
        self._synthesizer = synthesizer

    async def query(
        self, query: str, **kwargs: Any
    ) -> QueryEngineResponse | QueryEngineError:
        """Process a query and return an answer with sources.

        Args:
            query: The user's query string.
            **kwargs: Query-specific parameters.

        Returns:
            Ok(QueryEngineResponse) on success.
            Err(QueryEngineError) on failure.
        """
        try:
            top_k = kwargs.get("top_k", 10)
            nodes_result = await self._retriever.retrieve(query, top_k=top_k)

            if nodes_result.is_err():
                error = nodes_result.unwrap_err()
                return QueryEngineError(f"Retrieval failed ({type(error).__name__})")

            nodes = nodes_result.unwrap()

            for postprocessor in self._postprocessors:
                post_result = await postprocessor.postprocess(nodes)
                if post_result.is_err():
                    error = post_result.unwrap_err()
                    return QueryEngineError(
                        f"Postprocessing failed ({type(error).__name__})"
                    )
                nodes = post_result.unwrap()

            citations: list[Citation] = []
            for node in nodes:
                # Nodes can be any ``SearchResultProtocol`` implementation:
                # the canonical ``RAGSearchResult`` carries its text through
                # ``.document`` (exposed as ``.text``), while internal node
                # types carry ``.content``/``.id`` directly.  Read both
                # shapes so the engine works over ``VectorStoreIndex``
                # retrievers without a node-type shim.
                node_text = getattr(node, "content", None)
                if node_text is None:
                    node_text = getattr(node, "text", None) or ""
                node_id = getattr(node, "id", None)
                if node_id is None:
                    node_id = getattr(getattr(node, "document", None), "id", None)
                    node_id = node_id or ""
                citations.append(
                    Citation(
                        node_id=str(node_id),
                        text=str(node_text)[:200],
                        score=node.score,
                    )
                )

            answer = query
            tokens = 0
            cost = 0.0

            if self._synthesizer is not None:
                synth_result = await self._synthesizer.synthesize(query, nodes)
                if synth_result.is_ok():
                    response = synth_result.unwrap()
                    answer = response.answer
                    tokens = getattr(response, "tokens", 0)
                    cost = getattr(response, "cost", 0.0)
                else:
                    # Graceful degradation: fall back to echoing the
                    # query, but make the failure observable — a silent
                    # Err here meant synthesis failures (rate limits,
                    # timeouts) were invisible in logs and metrics.
                    error = synth_result.unwrap_err()
                    logger.error("synthesis_failed", error_type=type(error).__name__)

            return QueryEngineResponse(
                answer=answer,
                source_nodes=nodes,
                citations=citations,
                tokens=tokens,
                cost=cost,
            )

        except Exception as exc:  # noqa: BLE001 — exception boundary: log error_type, then map to a typed error
            error_type = type(exc).__name__
            logger.error("query_failed", error_type=error_type)
            return QueryEngineError(f"Query failed ({error_type})")

    async def astream_query(
        self, query: str, **kwargs: Any
    ) -> AsyncIterator[QueryEngineResponse | QueryEngineError]:
        """Stream query results.

        Args:
            query: The user's query string.
            **kwargs: Query-specific parameters.

        Yields:
            QueryEngineResponse on success, QueryEngineError on failure.
        """
        result = await self.query(query, **kwargs)
        if isinstance(result, QueryEngineError):
            yield result
        else:
            yield result


__all__ = ["RetrieverQueryEngine"]
