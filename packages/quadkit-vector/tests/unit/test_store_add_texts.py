"""Store-level ``add_texts`` coverage for the Weaviate and Chroma backends.

Both drivers answer the protocol's ``add_texts`` by resolving a collection and
delegating to it, so the two tests here are the same shape against two fakes.
The Weaviate SDK is optional and imported inside the methods, so it is stubbed
before the backend import.
"""

from __future__ import annotations

import sys
from unittest.mock import AsyncMock, MagicMock

import pytest

_weaviate_stub = MagicMock()
_weaviate_stub.classes = MagicMock()
sys.modules.setdefault("weaviate", _weaviate_stub)
sys.modules.setdefault("weaviate.auth", MagicMock())
sys.modules.setdefault("weaviate.classes", MagicMock())
sys.modules.setdefault("weaviate.classes.config", MagicMock())
sys.modules.setdefault("weaviate.classes.data", MagicMock())
sys.modules.setdefault("weaviate.classes.query", MagicMock())
sys.modules.setdefault("weaviate.connect", MagicMock())

from quadkit.vector.backends.chroma import ChromaStore  # noqa: E402
from quadkit.vector.backends.weaviate import WeaviateStore  # noqa: E402
from quadkit.vector.config import ChromaConfig, WeaviateConfig  # noqa: E402
from quadkit.vector.exceptions import CollectionNotFoundError  # noqa: E402


def _chroma_store() -> ChromaStore:
    collection = MagicMock()
    collection.metadata = {"hnsw:space": "cosine"}
    client = MagicMock()
    client.get_collection = MagicMock(return_value=collection)
    store = ChromaStore(ChromaConfig())
    store._client = client
    return store


def _weaviate_store() -> WeaviateStore:
    raw = MagicMock()
    raw.data.insert_many = AsyncMock(return_value=MagicMock(errors={}))
    collections = MagicMock()
    collections.exists = AsyncMock(return_value=True)
    collections.get = MagicMock(return_value=raw)
    client = MagicMock()
    client.collections = collections
    store = WeaviateStore(WeaviateConfig())
    store._client = client
    return store


class TestChromaStoreAddTexts:
    async def test_delegates_to_the_configured_collection(self) -> None:
        store = _chroma_store()

        result = await store.add_texts(["first", "second"], [[0.1, 0.2], [0.3, 0.4]])

        assert result.upserted_count == 2
        store._client.get_collection.assert_called_with("default")

    async def test_guards_its_inputs(self) -> None:
        store = _chroma_store()
        with pytest.raises(ValueError, match="embeddings"):
            await store.add_texts(["first"])

        store._client.get_collection = MagicMock(side_effect=ValueError("gone"))
        with pytest.raises(CollectionNotFoundError):
            await store.add_texts(["first"], [[0.1]], collection_name="ghost")


class TestWeaviateStoreAddTexts:
    @pytest.mark.asyncio
    async def test_delegates_to_the_default_collection(self) -> None:
        store = _weaviate_store()

        result = await store.add_texts(["first", "second"], [[0.1, 0.2], [0.3, 0.4]])

        assert result.upserted_count == 2
        store._client.collections.exists.assert_awaited_with("default")

    @pytest.mark.asyncio
    async def test_guards_its_inputs(self) -> None:
        store = _weaviate_store()
        with pytest.raises(ValueError, match="embeddings"):
            await store.add_texts(["first"])

        store._client.collections.exists = AsyncMock(return_value=False)
        with pytest.raises(CollectionNotFoundError):
            await store.add_texts(["first"], [[0.1]], collection_name="ghost")
