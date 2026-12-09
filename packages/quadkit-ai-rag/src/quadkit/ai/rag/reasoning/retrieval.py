"""Index-scoped search adaptation for reasoning, without a concrete backend dependency."""

from __future__ import annotations

from typing import Any

from quadkit.contracts.search import SearchEngineProtocol
from quadkit.result import Result


def validate_index_name(index_name: str) -> str:
    if not isinstance(index_name, str) or not index_name.strip():
        raise ValueError("Reasoning requires a non-empty search index name")
    return index_name


async def retrieve_context(
    engine: SearchEngineProtocol, *, index_name: str, query: str, limit: int
) -> list[Any]:
    """Unwrap canonical search results and surface errors before answer generation.

    Older index-scoped integrations returning raw lists remain supported. There
    is deliberately no retry without an index: that could search the wrong corpus.
    """
    response = await engine.search(index=index_name, query=query, limit=limit)
    if isinstance(response, Result):
        if response.is_err():
            raise response.unwrap_err()
        response = response.unwrap()
    if isinstance(response, list):
        return response
    # SearchResponse is supplied by the optional provider; use its public shape rather
    # than importing that optional concrete package into RAG.
    results = getattr(response, "results", None)
    if not isinstance(results, list):
        raise TypeError("Search must return a result list or SearchResponse")
    return [hit.data for hit in results]
