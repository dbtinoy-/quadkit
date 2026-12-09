"""RouterQueryEngine - Query engine that dispatches to appropriate engine based on router."""

from __future__ import annotations

from collections.abc import AsyncIterator
import inspect
from typing import Any, cast

from quadkit.contracts.ai.index import (
    QueryEngineError,
    QueryEngineResponse,
)
from quadkit.logging import (
    get_logger,
)

logger = get_logger(__name__)


class RouterQueryEngine:
    """Query engine that routes queries to different query engines based on a router.

    Uses a router to determine which query engine should handle a given query.

    Example:
        >>> engine = RouterQueryEngine(
        ...     routers={"sql": router, "vector": vector_router},
        ...     query_engines={"sql": sql_engine, "vector": vector_engine},
        ...     default_engine=default_engine,
        ... )
        >>> result = await engine.query("What is in the database?")
    """

    def __init__(
        self,
        routers: dict[str, Any],
        query_engines: dict[str, Any],
        default_engine: Any | None = None,
    ) -> None:
        """Initialize RouterQueryEngine.

        Args:
            routers: Mapping of source names to router instances.
            query_engines: Mapping of source names to query engine instances.
            default_engine: Default query engine to use when routing fails.
        """
        self._routers = routers
        self._query_engines = query_engines
        self._default_engine = default_engine

    def _engine_for_route(self, route: str) -> tuple[Any | None, str | None]:
        """Resolve the engine for *route*, falling back to the default engine.

        Returns:
            Tuple of (engine, error_message) — exactly one is None.
        """
        engine = self._query_engines.get(route)
        if engine is None:
            engine = self._default_engine
        if engine is None:
            return None, f"No query engine found for route: {route}"
        return engine, None

    async def query(
        self, query: str, **kwargs: Any
    ) -> QueryEngineResponse | QueryEngineError:
        """Process a query by routing to the appropriate query engine.

        Args:
            query: The user's query string.
            **kwargs: Query-specific parameters.

        Returns:
            Ok(QueryEngineResponse) on success.
            Err(QueryEngineError) on failure.
        """
        try:
            route = await self._route_query(query)
            engine, error = self._engine_for_route(route)
            if engine is None:
                return QueryEngineError(error or "No query engine available")

            return cast(
                "QueryEngineResponse | QueryEngineError",
                await engine.query(query, **kwargs),
            )

        except Exception as exc:  # noqa: BLE001 — exception boundary: log error_type, then map to a typed error
            error_type = type(exc).__name__
            logger.error("router_query_failed", error_type=error_type)
            return QueryEngineError(f"Query failed ({error_type})")

    async def astream_query(
        self, query: str, **kwargs: Any
    ) -> AsyncIterator[QueryEngineResponse | QueryEngineError]:
        """Stream query results by proxying the routed engine's stream.

        Falls back to a single-chunk stream when the routed engine does
        not implement ``astream_query``.

        Args:
            query: The user's query string.
            **kwargs: Query-specific parameters.

        Yields:
            QueryEngineResponse chunks on success, QueryEngineError on failure.
        """
        try:
            route = await self._route_query(query)
            engine, error = self._engine_for_route(route)
            if engine is None:
                yield QueryEngineError(error or "No query engine available")
                return

            stream = getattr(engine, "astream_query", None)
            if callable(stream):
                async for chunk in stream(query, **kwargs):
                    yield chunk
            else:
                yield await engine.query(query, **kwargs)
        except Exception as exc:  # noqa: BLE001 — exception boundary: log error_type, then map to a typed error
            error_type = type(exc).__name__
            logger.error("router_query_failed", error_type=error_type)
            yield QueryEngineError(f"Query failed ({error_type})")

    async def _route_query(self, query: str) -> str:
        """Route a query to the appropriate source.

        Args:
            query: The query to route.

        Returns:
            Source name to use.
        """
        for source_name, router in self._routers.items():
            try:
                if hasattr(router, "route"):
                    result = await router.route(query)
                elif hasattr(router, "predict"):
                    result = await router.predict(query)
                elif callable(router):
                    result = router(query)
                    if inspect.isawaitable(result):
                        result = await result
                else:
                    continue

                if result:
                    return source_name
            except Exception as exc:  # noqa: BLE001 — exception boundary: log error_type, then map to a typed error
                logger.warning(
                    "router_failed",
                    error_type=type(exc).__name__,
                )
                continue

        return "default"


__all__ = ["RouterQueryEngine"]
