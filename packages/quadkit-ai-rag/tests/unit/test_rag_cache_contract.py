"""Round-64 pins: RAG cache — platform Result contract + stats + reranking alignment.

``RAGCache`` declares a platform ``CacheBackendProtocol`` backend, but
was written against a raw-value contract.  The audit found three
families of defects, all fixed and pinned here:

- **Backend errors conflated with hits/misses.**  The platform
  protocol returns ``Result`` from every call, but the manager treated
  the return values as bare data — an ``Err`` from ``get`` was a
  truthy object, so it was counted as a *hit* and returned as the
  cached value.  Results are now unwrapped: errors count as
  ``errors``, clean absences count as ``misses``.
- **Misses miscounted as errors.**  ``get_embedding`` counted a clean
  miss as ``misses`` while the other four getters
  (retrieval/document/reranking/query-transformation) counted it as
  ``errors`` — inflating error counts and silently corrupting
  ``hit_rate`` for most store families.
- **Reranking score misalignment.**  The cache key is order-*insensitive*
  (sorted document ids) but the value was a positionally aligned score
  *list* — a hit for a different order of the same document set served
  silently wrong scores.  Scores are now stored keyed by document id
  and re-aligned to the requested order on read; legacy list payloads
  (order unknowable) are treated as misses.
"""

from __future__ import annotations

from typing import Any

from _test_rag_cache_support import MockCacheBackend
import pytest

from quadkit.ai.rag.cache import RAGCache
from quadkit.ai.rag.cache.keys import CacheKeyBuilder
from quadkit.contracts.infra.cache import CacheError
from quadkit.result import Err


class _ErrBackend:
    """Backend whose every operation fails with CacheError."""

    def __init__(self, error_message: str = "backend down") -> None:
        self._data: dict[str, Any] = {}
        self._error_message = error_message

    def _err(self) -> Any:
        return Err(CacheError(self._error_message))

    async def get(self, key: str) -> Any:
        return self._err()

    async def set(self, key: str, value: Any, ttl: int | None = None) -> Any:
        return self._err()

    async def delete(self, key: str) -> Any:
        return self._err()

    async def delete_pattern(self, pattern: str) -> Any:
        return self._err()

    async def clear(self) -> Any:
        return self._err()


class TestMissCounting:
    async def test_retrieval_miss_counts_as_miss(self) -> None:
        cache = RAGCache(backend=MockCacheBackend())
        assert await cache.get_retrieval("cold") is None
        stats = await cache.get_stats()
        assert stats["misses"] == 1
        assert stats["errors"] == 0

    async def test_document_miss_counts_as_miss(self) -> None:
        cache = RAGCache(backend=MockCacheBackend())
        assert await cache.get_document("cold") is None
        stats = await cache.get_stats()
        assert stats["misses"] == 1
        assert stats["errors"] == 0

    async def test_reranking_miss_counts_as_miss(self) -> None:
        cache = RAGCache(backend=MockCacheBackend())
        assert await cache.get_reranking("q", ["d1"], "m") is None
        stats = await cache.get_stats()
        assert stats["misses"] == 1
        assert stats["errors"] == 0

    async def test_query_transformation_miss_counts_as_miss(self) -> None:
        cache = RAGCache(backend=MockCacheBackend())
        assert await cache.get_query_transformation("q", "rewrite") is None
        stats = await cache.get_stats()
        assert stats["misses"] == 1
        assert stats["errors"] == 0

    async def test_hit_rate_across_families(self) -> None:
        """The miscount made hit_rate 100% for every family except
        embeddings; mixed traffic must yield the true ratio."""
        cache = RAGCache(backend=MockCacheBackend())
        await cache.cache_retrieval("q", [{"c": 1}])
        await cache.cache_document("d1", {"c": 1})
        # 2 hits
        await cache.get_retrieval("q")
        await cache.get_document("d1")
        # 2 misses (other families)
        await cache.get_retrieval("other")
        await cache.get_document("other")
        stats = await cache.get_stats()
        assert stats["hits"] == 2
        assert stats["misses"] == 2
        assert stats["errors"] == 0
        assert stats["hit_rate"] == pytest.approx(0.5)


class TestBackendErrorSemantics:
    async def test_get_error_counts_as_error_not_hit_or_miss(self) -> None:
        cache = RAGCache(backend=_ErrBackend())
        assert await cache.get_embedding("t", "m") is None
        stats = await cache.get_stats()
        assert stats["errors"] == 1
        assert stats["hits"] == 0
        assert stats["misses"] == 0

    async def test_backend_error_log_omits_error_text_and_cache_key(
        self, monkeypatch
    ) -> None:
        from unittest.mock import MagicMock

        import quadkit.ai.rag.cache.manager as cache_module

        sentinel = "SENTINEL-sensitive-cache-failure"
        mock_logger = MagicMock()
        monkeypatch.setattr(cache_module, "logger", mock_logger)
        cache = RAGCache(backend=_ErrBackend(sentinel))

        assert await cache.get_embedding(sentinel, "model") is None

        mock_logger.warning.assert_called_once_with(
            "cache_backend_error",
            operation="get_embedding",
            error_type="CacheError",
        )
        assert sentinel not in str(mock_logger.mock_calls)

    async def test_set_error_counts_as_error_not_set(self) -> None:
        cache = RAGCache(backend=_ErrBackend())
        await cache.cache_embedding("t", "m", [0.1])
        stats = await cache.get_stats()
        assert stats["errors"] == 1
        assert stats["sets"] == 0

    async def test_delete_error_returns_false_and_counts(self) -> None:
        cache = RAGCache(backend=_ErrBackend())
        assert await cache.invalidate("k") is False
        stats = await cache.get_stats()
        assert stats["errors"] == 1
        assert stats["deletes"] == 0

    async def test_delete_pattern_error_returns_zero_and_counts(self) -> None:
        cache = RAGCache(backend=_ErrBackend())
        assert await cache.invalidate_pattern("rag:*") == 0
        stats = await cache.get_stats()
        assert stats["errors"] == 1

    async def test_delete_pattern_supported_by_backend(self) -> None:
        """Regression: the manager used to probe for ``invalidate_pattern``
        — a method the platform protocol never had — so pattern
        invalidation always reported 'not supported'."""
        backend = MockCacheBackend()
        cache = RAGCache(backend=backend)
        await cache.cache_document("d1", {"a": 1})
        await cache.cache_document("d2", {"a": 2})
        count = await cache.invalidate_pattern("document:")
        assert count == 2
        assert backend._data == {}

    async def test_clear_error_counts(self) -> None:
        cache = RAGCache(backend=_ErrBackend())
        await cache.clear()
        stats = await cache.get_stats()
        assert stats["errors"] == 1


class TestRerankingAlignment:
    async def test_scores_realigned_to_requested_order(self) -> None:
        """THE regression: the key is order-insensitive but the value
        used to be a positionally aligned list — a different order of
        the same set served the wrong scores."""
        cache = RAGCache(backend=MockCacheBackend())
        await cache.cache_reranking("q", ["docA", "docB", "docC"], "m", [0.9, 0.5, 0.1])
        # Same set, different order.
        cached = await cache.get_reranking("q", ["docC", "docA", "docB"], "m")
        assert cached == [0.1, 0.9, 0.5]

    async def test_same_order_round_trip(self) -> None:
        cache = RAGCache(backend=MockCacheBackend())
        await cache.cache_reranking("q", ["a", "b"], "m", [0.7, 0.3])
        assert await cache.get_reranking("q", ["a", "b"], "m") == [0.7, 0.3]

    async def test_legacy_list_payload_is_a_miss(self) -> None:
        """A positionally aligned list (pre-fix payload) cannot be
        re-aligned — the original order is unknowable.  It must be a
        miss, not a wrong-score hit."""
        backend = MockCacheBackend()
        cache = RAGCache(backend=backend)
        key = CacheKeyBuilder.build_reranking_key("q", ["a", "b"], "m")
        await backend.set(key, [0.7, 0.3], ttl=None)  # legacy shape
        assert await cache.get_reranking("q", ["a", "b"], "m") is None
        stats = await cache.get_stats()
        assert stats["hits"] == 0
        assert stats["misses"] == 1

    async def test_partial_map_is_a_miss(self) -> None:
        """A map missing one of the requested documents must not be
        served with a hole in it."""
        backend = MockCacheBackend()
        cache = RAGCache(backend=backend)
        key = CacheKeyBuilder.build_reranking_key("q", ["a", "b"], "m")
        await backend.set(key, {"a": 0.7}, ttl=None)  # 'b' missing
        assert await cache.get_reranking("q", ["a", "b"], "m") is None

    async def test_different_sets_do_not_collide(self) -> None:
        cache = RAGCache(backend=MockCacheBackend())
        await cache.cache_reranking("q", ["a", "b"], "m", [0.9, 0.8])
        assert await cache.get_reranking("q", ["a", "c"], "m") is None

    async def test_mismatched_lengths_rejected(self) -> None:
        """Silent truncation of a misaligned (ids, scores) pair would
        poison the cache — it must fail fast."""
        cache = RAGCache(backend=MockCacheBackend())
        with pytest.raises(ValueError, match="equal length"):
            await cache.cache_reranking("q", ["a", "b"], "m", [0.9])
