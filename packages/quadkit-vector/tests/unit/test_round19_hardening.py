"""Round-19 hardening pins for quadkit-vector.

Covers:
- VectorStoreAdapter: SDK error classes outside the old narrow tuple
  (ConnectionError/OSError/ValueError/RuntimeError) must be converted to
  Err(VectorStoreError) / UNHEALTHY, never escape raw (matching the
  sibling DocumentStoreAdapter's adapter-boundary convention)
- DI VectorProvider.health_check: a store probe raising a foreign error
  type must report UNHEALTHY, not propagate
- EmbeddingCache: best-effort boundaries never fail the caller
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.contracts.core import HealthStatus
from quadkit.contracts.data.vector.types import DeleteResult, UpsertResult
from quadkit.vector.adapters.vector_store import VectorStoreAdapter
from quadkit.vector.config import VectorConfig
from quadkit.vector.exceptions import VectorError as VectorStoreError

# A plain Exception is not a subclass of the old narrow tuple
# (ConnectionError, OSError, ValueError, RuntimeError) — it models an
# SDK-specific error class (e.g. asyncpg.PostgresError).
SDK_ERROR = Exception("backend sdk exploded")


@pytest.fixture
def config() -> VectorConfig:
    return VectorConfig(
        backend="qdrant",
        collection_name="test_collection",
        default_dimension=3,
    )


@pytest.fixture
def adapter(config) -> tuple[VectorStoreAdapter, MagicMock]:
    """Adapter with a live collection whose methods can be made to raise."""
    store = MagicMock()
    collection = MagicMock()
    collection.upsert = AsyncMock(return_value=UpsertResult(upserted_count=1))
    collection.search = AsyncMock(return_value=[])
    collection.delete = AsyncMock(return_value=DeleteResult(deleted_count=1))
    collection.count = AsyncMock(return_value=1)
    store.get_collection = AsyncMock(return_value=collection)
    adapter = VectorStoreAdapter(
        infra_store=store,
        collection_name="test_collection",
        dimension=3,
        config=config,
    )
    adapter._collection = collection
    return adapter, collection


class TestAdapterErrorBoundary:
    @pytest.mark.asyncio
    async def test_add_converts_foreign_error_to_err(self, adapter):
        adapter_instance, collection = adapter
        collection.upsert = AsyncMock(side_effect=SDK_ERROR)
        from quadkit.contracts.ai.vector import Document

        result = await adapter_instance.add(
            [Document(id="d1", text="x", embedding=[1.0, 0.0, 0.0])]
        )
        assert result.is_err()
        assert "sdk exploded" in str(result.unwrap_err())

    @pytest.mark.asyncio
    async def test_search_converts_foreign_error_to_err(self, adapter):
        adapter_instance, collection = adapter
        collection.search = AsyncMock(side_effect=SDK_ERROR)
        result = await adapter_instance.search([1.0, 0.0, 0.0], top_k=3)
        assert result.is_err()
        assert "sdk exploded" in str(result.unwrap_err())

    @pytest.mark.asyncio
    async def test_delete_converts_foreign_error_to_err(self, adapter):
        adapter_instance, collection = adapter
        collection.delete = AsyncMock(side_effect=SDK_ERROR)
        result = await adapter_instance.delete(["d1"])
        assert result.is_err()
        assert "sdk exploded" in str(result.unwrap_err())

    @pytest.mark.asyncio
    async def test_ensure_collection_failure_converts_to_err(self, config):
        """A foreign error during lazy collection init must not escape raw."""
        store = MagicMock()
        store.collection_exists = AsyncMock(side_effect=SDK_ERROR)
        adapter = VectorStoreAdapter(
            infra_store=store,
            collection_name="test_collection",
            dimension=3,
            config=config,
        )
        from quadkit.contracts.ai.vector import Document

        result = await adapter.add(
            [Document(id="d1", text="x", embedding=[1.0, 0.0, 0.0])]
        )
        assert result.is_err()

    @pytest.mark.asyncio
    async def test_health_check_reports_unhealthy_on_foreign_error(self, adapter):
        adapter_instance, collection = adapter
        collection.count = AsyncMock(side_effect=SDK_ERROR)
        result = await adapter_instance.health_check()
        assert result.status is HealthStatus.UNHEALTHY


class TestProviderHealthCheckBoundary:
    @pytest.mark.asyncio
    async def test_foreign_store_error_reports_unhealthy(self):
        from quadkit.vector.di.provider import VectorProvider

        provider = VectorProvider.__new__(VectorProvider)
        provider._config = VectorConfig(
            backend="qdrant",
            collection_name="test_collection",
            default_dimension=3,
        )
        store = MagicMock()
        store.health_check = AsyncMock(side_effect=SDK_ERROR)
        provider._store = store
        provider._store_services = []

        # Must not raise — a health probe reporting UNHEALTHY is the contract.
        result = await provider.health_check()
        assert result.status is HealthStatus.UNHEALTHY


class TestEmbeddingCacheNeverFailsCaller:
    @pytest.fixture
    def cache(self):
        from quadkit.vector.embedding.cache import EmbeddingCache

        service = MagicMock()
        service.get = AsyncMock()
        service.set = AsyncMock()
        service.delete = AsyncMock()
        return EmbeddingCache(cache_service=service), service

    @pytest.mark.asyncio
    async def test_get_returns_none_on_foreign_error(self, cache):
        c, service = cache
        service.get = AsyncMock(side_effect=MemoryError("disk full"))
        assert await c.get("text", model="m") is None

    @pytest.mark.asyncio
    async def test_set_returns_false_on_foreign_error(self, cache):
        c, service = cache
        service.set = AsyncMock(side_effect=MemoryError("disk full"))
        assert await c.set("text", [1.0, 0.0], model="m") is False

    @pytest.mark.asyncio
    async def test_delete_returns_false_on_foreign_error(self, cache):
        c, service = cache
        service.delete = AsyncMock(side_effect=MemoryError("disk full"))
        assert await c.delete("text", model="m") is False
