"""Compliance runners for backends that need no live infrastructure.

The shared ``VectorStoreCompliance`` suite (``quadkit-testing``) previously
had exactly one subclass in this repo — a Qdrant-server stub whose
``create_store`` unconditionally skips. These two runners execute the suite
for real: the in-memory backend, and Qdrant in-process local mode
(``url=":memory:"``) through the actual ``qdrant-client`` SDK.

The Qdrant runner adapts two cases: Qdrant point ids are ``int | UUID``
while the suite uses opaque strings (``"test-id-1"``), so those two tests
run with UUID-hex ids instead. Everything asserted is identical.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from quadkit.testing.compliance import VectorStoreCompliance

pytestmark = [pytest.mark.integration]


class TestMemoryVectorStoreCompliance(VectorStoreCompliance):
    """In-memory backend satisfies the shared vector-store contract."""

    async def create_store(self) -> Any:
        from quadkit.vector.backends.memory import MemoryVectorStore
        from quadkit.vector.config import MemoryConfig

        store = MemoryVectorStore(config=MemoryConfig())
        await store.connect()
        return store


class TestQdrantLocalVectorStoreCompliance(VectorStoreCompliance):
    """Qdrant local mode (real SDK, no server) satisfies the contract."""

    async def create_store(self) -> Any:
        pytest.importorskip("qdrant_client", reason="qdrant extra not installed")
        from quadkit.vector.backends.qdrant import QdrantStore
        from quadkit.vector.config import QdrantConfig

        store = QdrantStore(QdrantConfig(url=":memory:", prefer_grpc=False))
        await store.connect()
        return store

    async def test_get_by_ids(self) -> None:
        """get() retrieves vectors by their IDs (UUID-hex: Qdrant ids are int|UUID)."""
        from quadkit.contracts.data.vector.types import CollectionConfig, VectorRecord

        store = await self.create_store()
        name = self._collection_name()
        await store.create_collection(CollectionConfig(name=name, dimension=4))
        try:
            collection = await store.get_collection(name)
            record_id = uuid.uuid4().hex
            await collection.upsert(
                [VectorRecord(id=record_id, vector=[0.1, 0.2, 0.3, 0.4])]
            )
            found = await collection.get([record_id])
            assert len(found) == 1
            assert found[0].id == record_id
        finally:
            await store.delete_collection(name)

    async def test_delete_by_ids(self) -> None:
        """delete() removes vectors by ID (UUID-hex: Qdrant ids are int|UUID)."""
        from quadkit.contracts.data.vector.types import CollectionConfig, VectorRecord

        store = await self.create_store()
        name = self._collection_name()
        await store.create_collection(CollectionConfig(name=name, dimension=4))
        try:
            collection = await store.get_collection(name)
            record_id = uuid.uuid4().hex
            await collection.upsert(
                [VectorRecord(id=record_id, vector=[0.1, 0.2, 0.3, 0.4])]
            )
            await collection.delete([record_id])
            found = await collection.get([record_id])
            assert len(found) == 0
        finally:
            await store.delete_collection(name)
