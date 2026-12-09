from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from quadkit.contracts.ai.cache import CacheBackendProtocol
    from quadkit.result import Result

from quadkit.ai.rag.cache.base import RAGCacheConfig
from quadkit.ai.rag.cache.keys import CacheKeyBuilder
from quadkit.ai.rag.cache.stats import RAGCacheStats
from quadkit.logging import (
    get_logger,
)

logger = get_logger(__name__)


class _BackendFailure:
    """Sentinel distinguishing a backend error from a clean miss."""


_BACKEND_FAILURE = _BackendFailure()


def _log_backend_error(operation: str, error: Any) -> None:
    """Log only safe error metadata for cache backend failures."""
    logger.warning(
        "cache_backend_error",
        operation=operation,
        error_type=type(error).__name__,
    )


class RAGCache:
    """Caching layer for RAG operations delegating to platform CacheBackendProtocol."""

    def __init__(
        self, backend: CacheBackendProtocol, config: RAGCacheConfig | None = None
    ):
        """Initialize RAG cache.

        Args:
            backend: The platform's cache backend
            config: Optional configuration
        """
        self.backend = backend
        self.config = config or RAGCacheConfig()
        self._stats = RAGCacheStats()

    # ── backend contract helpers ─────────────────────────────────────

    def _unwrap(self, result: Result[Any, Any], operation: str) -> Any:
        """Unwrap a backend ``Result``.

        Backend failures count as *errors* (and surface as the
        ``_BACKEND_FAILURE`` sentinel) — they must not be conflated
        with clean misses or, worse, returned as hit values.
        """
        if result.is_err():
            self._stats.errors += 1
            _log_backend_error(operation, result.unwrap_err())
            return _BACKEND_FAILURE
        return result.unwrap()

    async def _set_value(
        self, key: str, value: Any, ttl: int | None, operation: str
    ) -> None:
        """Store *value*; count Ok as a set, Err as an error."""
        result = await self.backend.set(key, value, ttl=ttl)
        if result.is_ok():
            self._stats.sets += 1
        else:
            self._stats.errors += 1
            _log_backend_error(operation, result.unwrap_err())

    # ── store families ───────────────────────────────────────────────

    async def cache_embedding(
        self,
        text: str,
        model: str,
        embedding: list[float],
    ) -> None:
        """Cache an embedding vector."""
        key = CacheKeyBuilder.build_embedding_key(text, model, self.config.key_prefix)
        await self._set_value(
            key, embedding, self.config.embedding_ttl, "set_embedding"
        )

    async def get_embedding(
        self,
        text: str,
        model: str,
    ) -> list[float] | None:
        """Get cached embedding vector."""
        key = CacheKeyBuilder.build_embedding_key(text, model, self.config.key_prefix)
        value = self._unwrap(await self.backend.get(key), "get_embedding")
        if value is _BACKEND_FAILURE:
            return None
        if value is None:
            self._stats.misses += 1
            return None

        self._stats.hits += 1
        return cast("list[float]", value)

    async def cache_retrieval(
        self,
        query: str,
        results: list[dict[str, Any]],
        params: dict[str, Any] | None = None,
    ) -> None:
        """Cache retrieval results."""
        key = CacheKeyBuilder.build_retrieval_key(query, params, self.config.key_prefix)
        await self._set_value(key, results, self.config.retrieval_ttl, "set_retrieval")

    async def get_retrieval(
        self,
        query: str,
        params: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]] | None:
        """Get cached retrieval results."""
        key = CacheKeyBuilder.build_retrieval_key(query, params, self.config.key_prefix)
        value = self._unwrap(await self.backend.get(key), "get_retrieval")
        if value is _BACKEND_FAILURE:
            return None
        if value is None:
            self._stats.misses += 1
            return None

        self._stats.hits += 1
        return cast("list[dict[str, Any]]", value)

    async def cache_document(
        self,
        doc_id: str,
        document: dict[str, Any],
        config: dict[str, Any] | None = None,
    ) -> None:
        """Cache a preprocessed document."""
        key = CacheKeyBuilder.build_document_key(doc_id, config, self.config.key_prefix)
        await self._set_value(key, document, self.config.document_ttl, "set_document")

    async def get_document(
        self,
        doc_id: str,
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Get cached preprocessed document."""
        key = CacheKeyBuilder.build_document_key(doc_id, config, self.config.key_prefix)
        value = self._unwrap(await self.backend.get(key), "get_document")
        if value is _BACKEND_FAILURE:
            return None
        if value is None:
            self._stats.misses += 1
            return None

        self._stats.hits += 1
        return cast("dict[str, Any]", value)

    async def cache_reranking(
        self,
        query: str,
        document_ids: list[str],
        model: str,
        scores: list[float],
    ) -> None:
        """Cache reranking results.

        Scores are stored keyed by document id rather than as a
        positionally aligned list: the cache key is deliberately
        order-insensitive (sorted document ids), so a positionally
        aligned list could be served to a caller using a different
        order of the same set — silently wrong scores.
        """
        key = CacheKeyBuilder.build_reranking_key(
            query,
            document_ids,
            model,
            self.config.key_prefix,
        )
        if len(document_ids) != len(scores):
            msg = (
                f"document_ids and scores must have equal length "
                f"({len(document_ids)} != {len(scores)})"
            )
            raise ValueError(msg)
        score_map: dict[str, float] = dict(zip(document_ids, scores, strict=True))
        await self._set_value(
            key, score_map, self.config.reranking_ttl, "set_reranking"
        )

    async def get_reranking(
        self,
        query: str,
        document_ids: list[str],
        model: str,
    ) -> list[float] | None:
        """Get cached reranking scores aligned to *document_ids* order."""
        key = CacheKeyBuilder.build_reranking_key(
            query,
            document_ids,
            model,
            self.config.key_prefix,
        )
        value = self._unwrap(await self.backend.get(key), "get_reranking")
        if value is _BACKEND_FAILURE:
            return None
        if value is None:
            self._stats.misses += 1
            return None

        # A positionally aligned list (legacy payload) cannot be
        # re-aligned — the original order is unknown.  Treat as a miss
        # rather than serve possibly-wrong scores.
        if not isinstance(value, dict) or any(
            document_id not in value for document_id in document_ids
        ):
            self._stats.misses += 1
            return None

        self._stats.hits += 1
        return [value[document_id] for document_id in document_ids]

    async def cache_query_transformation(
        self,
        query: str,
        transformation_type: str,
        transformed: str | list[str],
        params: dict[str, Any] | None = None,
    ) -> None:
        """Cache query transformation results."""
        key = CacheKeyBuilder.build_query_transformation_key(
            query,
            transformation_type,
            params,
            self.config.key_prefix,
        )
        await self._set_value(
            key,
            transformed,
            self.config.query_transformation_ttl,
            "set_query_transformation",
        )

    async def get_query_transformation(
        self,
        query: str,
        transformation_type: str,
        params: dict[str, Any] | None = None,
    ) -> str | list[str] | None:
        """Get cached query transformation."""
        key = CacheKeyBuilder.build_query_transformation_key(
            query,
            transformation_type,
            params,
            self.config.key_prefix,
        )
        value = self._unwrap(await self.backend.get(key), "get_query_transformation")
        if value is _BACKEND_FAILURE:
            return None
        if value is None:
            self._stats.misses += 1
            return None

        self._stats.hits += 1
        return cast("str | list[str]", value)

    # ── invalidation ─────────────────────────────────────────────────

    async def invalidate(self, key: str) -> bool:
        """Invalidate a specific cache entry."""
        result = await self.backend.delete(key)
        if result.is_err():
            self._stats.errors += 1
            _log_backend_error("delete", result.unwrap_err())
            return False
        if result.unwrap():
            self._stats.deletes += 1
            return True
        return False

    async def invalidate_pattern(self, pattern: str) -> int:
        """Invalidate cache entries matching a pattern.

        Uses the platform protocol's ``delete_pattern`` method.
        """
        if hasattr(self.backend, "delete_pattern"):
            result = await self.backend.delete_pattern(pattern)
            if result.is_err():
                self._stats.errors += 1
                _log_backend_error("delete_pattern", result.unwrap_err())
                return 0
            count = result.unwrap()
            if count:
                self._stats.deletes += count
            return int(count)

        logger.warning("cache_pattern_invalidation_unsupported")
        return 0

    async def clear(self) -> None:
        """Clear all cache entries."""
        result = await self.backend.clear()
        if result.is_err():
            self._stats.errors += 1
            _log_backend_error("clear", result.unwrap_err())
        self._stats.deletes += 1

    # ── observability ────────────────────────────────────────────────

    async def get_stats(self) -> dict[str, Any]:
        """Get cache statistics."""
        total_entries = 0
        if hasattr(self.backend, "_data"):
            total_entries = len(self.backend._data)

        return {
            "hits": self._stats.hits,
            "misses": self._stats.misses,
            "sets": self._stats.sets,
            "deletes": self._stats.deletes,
            "errors": self._stats.errors,
            "hit_rate": self._stats.hit_rate,
            "total_operations": self._stats.total_operations,
            "total_entries": total_entries,
        }

    async def cleanup_expired(self) -> int:
        """Remove expired entries from cache (handled by backend)."""
        return 0
