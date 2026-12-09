"""Pinecone namespace tenancy: the namespace must reach every data-plane call.

Regression suite for the gap where ``PineconeNamespaceTenantResolver``
promised namespace isolation while no backend code passed ``namespace=``
anywhere, so all tenants shared the default namespace.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.contracts.data.vector import (
    DistanceMetric,
    SearchQuery,
    VectorRecord,
)
from quadkit.primitives.context import TENANT_ID
from quadkit.vector.backends.pinecone.backend import PineconeStore
from quadkit.vector.backends.pinecone.collection import PineconeCollection
from quadkit.vector.config import PineconeConfig
from quadkit.vector.tenancy.decorator import TenantVectorStoreDecorator
from quadkit.vector.tenancy.pinecone_namespace import (
    PineconeNamespaceTenantResolver,
)


def _make_index() -> MagicMock:
    index = MagicMock()
    index.upsert = AsyncMock(return_value=MagicMock(upserted_count=1))
    index.query = AsyncMock(return_value=MagicMock(matches=[]))
    index.fetch = AsyncMock(return_value=MagicMock(vectors={}))
    index.delete = AsyncMock()
    index.update = AsyncMock()
    stats = MagicMock()
    stats.total_vector_count = 100
    stats.namespaces = {}
    index.describe_index_stats = AsyncMock(return_value=stats)
    return index


def _make_collection(
    index: MagicMock, namespace: str | None = None
) -> PineconeCollection:
    return PineconeCollection(
        index, "idx", 3, DistanceMetric.COSINE, namespace=namespace
    )


def _make_store(namespace: str = "") -> tuple[PineconeStore, MagicMock]:
    config = PineconeConfig(api_key="k", index_name="idx", namespace=namespace)
    store = PineconeStore(config)
    client = MagicMock()
    desc = MagicMock()
    desc.dimension = 3
    desc.metric = "cosine"
    desc.host = "https://x.pinecone.io"
    client.describe_index = AsyncMock(return_value=desc)
    client.IndexAsyncio = MagicMock(return_value=_make_index())
    store._client = client
    return store, client


def _make_ctx(tenant_id: str | None) -> MagicMock:
    ctx = MagicMock()
    ctx.get.side_effect = lambda k, d=None: tenant_id if k == TENANT_ID else d
    return ctx


class TestCollectionNamespaceThreading:
    @pytest.mark.asyncio
    async def test_default_namespace_is_none_and_explicit(self) -> None:
        index = _make_index()
        col = _make_collection(index)
        await col.upsert([VectorRecord(id="1", vector=[0.1, 0.2, 0.3])])
        assert index.upsert.call_args[1]["namespace"] is None

    @pytest.mark.asyncio
    async def test_every_data_plane_call_carries_namespace(self) -> None:
        index = _make_index()
        col = _make_collection(index, namespace="t1")
        await col.upsert([VectorRecord(id="1", vector=[0.1, 0.2, 0.3])])
        await col.search(SearchQuery(vector=[0.1, 0.2, 0.3], top_k=1))
        await col.get(["1"])
        await col.delete(["1"])
        await col.delete_by_filter({"k": "v"})
        await col.update_metadata("1", {"k": "v"})
        assert index.upsert.call_args[1]["namespace"] == "t1"
        assert index.query.call_args[1]["namespace"] == "t1"
        assert index.fetch.call_args[1]["namespace"] == "t1"
        assert index.delete.call_args[1]["namespace"] == "t1"
        assert index.update.call_args[1]["namespace"] == "t1"

    @pytest.mark.asyncio
    async def test_count_reads_namespace_slice(self) -> None:
        index = _make_index()
        entry = MagicMock()
        entry.vector_count = 7
        index.describe_index_stats = AsyncMock(
            return_value=MagicMock(total_vector_count=100, namespaces={"t1": entry})
        )
        col = _make_collection(index, namespace="t1")
        assert await col.count() == 7

    @pytest.mark.asyncio
    async def test_count_without_namespace_reads_total(self) -> None:
        index = _make_index()
        col = _make_collection(index)
        assert await col.count() == 100

    @pytest.mark.asyncio
    async def test_count_missing_namespace_entry_falls_back_to_total(self) -> None:
        index = _make_index()
        col = _make_collection(index, namespace="unknown")
        assert await col.count() == 100


class TestStoreNamespaceBinding:
    @pytest.mark.asyncio
    async def test_get_collection_uses_config_namespace(self) -> None:
        store, _ = _make_store(namespace="default-ns")
        col = await store.get_collection("idx")
        assert col._namespace == "default-ns"

    @pytest.mark.asyncio
    async def test_empty_config_namespace_means_default(self) -> None:
        store, _ = _make_store(namespace="")
        col = await store.get_collection("idx")
        assert col._namespace is None

    @pytest.mark.asyncio
    async def test_with_namespace_rebinds_a_copy(self) -> None:
        store, _ = _make_store(namespace="default-ns")
        scoped = store.with_namespace("tenant_a")
        assert scoped is not store
        assert scoped._client is store._client
        col = await scoped.get_collection("idx")
        assert col._namespace == "tenant_a"
        # Original untouched.
        col_orig = await store.get_collection("idx")
        assert col_orig._namespace == "default-ns"


class TestDecoratorNamespaceScoping:
    @pytest.mark.asyncio
    async def test_tenant_ctx_binds_namespace_keeps_logical_name(self) -> None:
        store, client = _make_store()
        decorator = TenantVectorStoreDecorator(
            inner=store,
            resolver=PineconeNamespaceTenantResolver(),
            ctx=_make_ctx("tenant_a"),
        )
        col = await decorator.get_collection("canon")
        assert col._namespace == "tenant_a"
        # The index name itself is NOT mangled: isolation is the namespace.
        client.describe_index.assert_awaited_once_with("canon")

    @pytest.mark.asyncio
    async def test_add_texts_carries_tenant_namespace(self) -> None:
        store, client = _make_store()
        store.collection_exists = AsyncMock(return_value=True)  # type: ignore[method-assign]
        decorator = TenantVectorStoreDecorator(
            inner=store,
            resolver=PineconeNamespaceTenantResolver(),
            ctx=_make_ctx("tenant_b"),
        )
        await decorator.add_texts(
            texts=["hello"],
            embeddings=[[0.1, 0.2, 0.3]],
            collection_name="canon",
        )
        index = client.IndexAsyncio.return_value
        assert index.upsert.call_args[1]["namespace"] == "tenant_b"

    @pytest.mark.asyncio
    async def test_no_tenant_uses_config_namespace(self) -> None:
        store, _ = _make_store(namespace="default-ns")
        decorator = TenantVectorStoreDecorator(
            inner=store,
            resolver=PineconeNamespaceTenantResolver(),
            ctx=_make_ctx(None),
        )
        col = await decorator.get_collection("canon")
        assert col._namespace == "default-ns"

    @pytest.mark.asyncio
    async def test_store_without_hook_is_returned_unchanged(self) -> None:
        from quadkit.vector.backends.memory import MemoryVectorStore
        from quadkit.vector.config import MemoryConfig

        inner = MemoryVectorStore(config=MemoryConfig())
        decorator = TenantVectorStoreDecorator(
            inner=inner,  # type: ignore[arg-type]
            resolver=PineconeNamespaceTenantResolver(),
            ctx=_make_ctx("tenant_a"),
        )
        assert decorator._scoped_inner("tenant_a") is inner
        assert decorator._scoped_inner(None) is inner

    def test_resolver_leaves_name_unchanged(self) -> None:
        assert PineconeNamespaceTenantResolver().resolve("idx", "t1") == "idx"
