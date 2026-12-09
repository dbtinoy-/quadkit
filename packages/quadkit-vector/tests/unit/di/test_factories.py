"""Tests for the AI-layer vector store factory (create_vector_store)."""

from __future__ import annotations

from quadkit.vector.config import VectorConfig
from quadkit.vector.di.factories import create_vector_store
from quadkit.vector.testing.mocks import MockVectorStore


class _FakeInfraStore:
    """Minimal infra-store double carrying an identity marker."""

    marker = "infra-store"


class _FakeCache:
    marker = "cache"


def _config(**kw) -> VectorConfig:
    return VectorConfig(**kw)


class TestInfraStorePath:
    async def test_wraps_infra_store_in_adapter(self) -> None:
        from quadkit.vector.adapters.vector_store import VectorStoreAdapter

        infra = _FakeInfraStore()
        store = await create_vector_store(
            _config(backend="chroma"),
            infra_store=infra,
        )
        assert isinstance(store, VectorStoreAdapter)
        assert store._infra_store is infra  # noqa: SLF001
        assert store._collection_name == "default"  # noqa: SLF001
        assert store._dimension == 1536  # noqa: SLF001

    async def test_collection_and_dimension_from_config(self) -> None:
        from quadkit.vector.adapters.vector_store import VectorStoreAdapter

        config = _config(collection_name="docs", default_dimension=384, backend="qdrant")
        store = await create_vector_store(config, infra_store=_FakeInfraStore())
        assert isinstance(store, VectorStoreAdapter)
        assert store._collection_name == "docs"  # noqa: SLF001
        assert store._dimension == 384  # noqa: SLF001

    async def test_embedding_fn_forwarded(self) -> None:
        from quadkit.vector.adapters.vector_store import VectorStoreAdapter

        async def _embed(texts: list[str]) -> list[list[float]]:
            return [[0.1, 0.2] for _ in texts]

        store = await create_vector_store(
            _config(backend="chroma"),
            infra_store=_FakeInfraStore(),
            embedding_fn=_embed,
        )
        assert isinstance(store, VectorStoreAdapter)
        assert store._embedding_fn is _embed  # noqa: SLF001


class TestMockFallback:
    async def test_no_infra_store_returns_mock(self) -> None:
        store = await create_vector_store(_config())
        assert isinstance(store, MockVectorStore)

    async def test_real_backend_without_infra_store_falls_back_to_mock(self) -> None:
        # No infra store registered: falls back to MockVectorStore (with a
        # warning) rather than failing — standalone/test scenarios.
        store = await create_vector_store(_config(backend="chroma"))
        assert isinstance(store, MockVectorStore)

    async def test_config_passed_to_mock(self) -> None:
        config = _config(default_dimension=64)
        store = await create_vector_store(config)
        assert isinstance(store, MockVectorStore)


class TestEmbeddingCache:
    async def test_cache_created_when_enabled(self) -> None:
        from quadkit.vector.adapters.vector_store import VectorStoreAdapter
        from quadkit.vector.embedding.cache import EmbeddingCache

        config = _config(
            backend="chroma",
            collection_name="kb",
            enable_cache=True,
            cache_ttl=120,
        )
        store = await create_vector_store(
            config,
            infra_store=_FakeInfraStore(),
            cache_backend=_FakeCache(),
        )
        assert isinstance(store, VectorStoreAdapter)
        assert isinstance(store._embedding_cache, EmbeddingCache)  # noqa: SLF001

    async def test_no_cache_when_disabled(self) -> None:
        from quadkit.vector.adapters.vector_store import VectorStoreAdapter

        config = _config(backend="chroma", enable_cache=False)
        store = await create_vector_store(
            config,
            infra_store=_FakeInfraStore(),
            cache_backend=_FakeCache(),
        )
        assert isinstance(store, VectorStoreAdapter)
        assert store._embedding_cache is None  # noqa: SLF001

    async def test_no_cache_without_backend(self) -> None:
        from quadkit.vector.adapters.vector_store import VectorStoreAdapter

        config = _config(backend="chroma", enable_cache=True)
        store = await create_vector_store(config, infra_store=_FakeInfraStore())
        assert isinstance(store, VectorStoreAdapter)
        assert store._embedding_cache is None  # noqa: SLF001


class TestModuleExports:
    def test_all(self) -> None:
        from quadkit.vector.di.factories import __all__ as factory_all

        assert "create_vector_store" in factory_all
