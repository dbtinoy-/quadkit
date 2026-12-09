"""Tenant-aware VectorStoreProtocol decorator.

Auto-resolves collection names using the current tenant context so
that each tenant operates on an isolated set of collections.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from quadkit.primitives.context import TENANT_ID, Context

if TYPE_CHECKING:
    from quadkit.contracts.core.health import HealthCheckResult
    from quadkit.contracts.data.vector.protocols import (
        VectorCollectionProtocol,
        VectorStoreProtocol,
    )
    from quadkit.contracts.data.vector.tenancy import TenantCollectionResolver
    from quadkit.contracts.data.vector.types import (
        CollectionConfig,
        CollectionInfo,
        UpsertResult,
    )


class TenantVectorStoreDecorator:
    """Wraps a ``VectorStoreProtocol``, automatically resolving collection
    names to tenant-scoped names before delegating.

    Lifecycle methods (``connect``, ``disconnect``, ``health_check``) and
    ``list_collections`` pass through without name resolution.

    Usage::

        from quadkit.vector.tenancy.decorator import TenantVectorStoreDecorator
        store = TenantVectorStoreDecorator(inner=backend, resolver=resolver, ctx=ctx)
        await store.get_collection("canon")  # → inner.get_collection("canon_t_{tid}")
    """

    def __init__(
        self,
        inner: VectorStoreProtocol,
        resolver: TenantCollectionResolver,
        ctx: Context,
    ) -> None:
        self._inner = inner
        self._resolver = resolver
        self._ctx = ctx

    def _tenant_id(self) -> str | None:
        return self._ctx.get(TENANT_ID)

    def _resolve(self, name: str, tenant_id: str | None) -> str:
        if tenant_id is None:
            return name
        return self._resolver.resolve(name, tenant_id)

    def _scoped_inner(self, tenant_id: str | None) -> VectorStoreProtocol:
        """Return the inner store bound to the current tenant namespace.

        Backends with native namespace isolation (Pinecone) expose
        ``with_namespace``; the decorator binds the current tenant id so
        data-plane calls carry it. Backends without that hook (everyone
        else) isolate by resolved collection name instead and are
        returned unchanged.
        """
        if tenant_id is None:
            return self._inner
        with_namespace = getattr(self._inner, "with_namespace", None)
        if with_namespace is None:
            return self._inner
        scoped: VectorStoreProtocol = with_namespace(tenant_id)
        return scoped

    async def connect(self) -> None:
        """Establish connection (delegates to inner)."""
        await self._inner.connect()

    async def disconnect(self) -> None:
        """Close connection (delegates to inner)."""
        await self._inner.disconnect()

    async def health_check(self, timeout: float = 5.0) -> HealthCheckResult:
        """Check store health (delegates to inner)."""
        return await self._inner.health_check(timeout)

    async def list_collections(self) -> list[CollectionInfo]:
        """List all collections (pass-through, no name resolution)."""
        return await self._inner.list_collections()

    async def create_collection(self, config: CollectionConfig) -> None:
        """Create a collection with tenant-scoped name."""
        resolved = self._resolve(config.name, self._tenant_id())
        from dataclasses import replace

        tenant_config = replace(config, name=resolved)
        await self._inner.create_collection(tenant_config)

    async def delete_collection(self, name: str) -> None:
        """Delete a tenant-scoped collection."""
        await self._inner.delete_collection(self._resolve(name, self._tenant_id()))

    async def collection_exists(self, name: str) -> bool:
        """Check if a tenant-scoped collection exists."""
        return await self._inner.collection_exists(
            self._resolve(name, self._tenant_id())
        )

    async def get_collection(self, name: str) -> VectorCollectionProtocol:
        """Get a tenant-scoped collection handle."""
        tenant_id = self._tenant_id()
        return await self._scoped_inner(tenant_id).get_collection(
            self._resolve(name, tenant_id)
        )

    async def add_texts(
        self,
        texts: list[str],
        embeddings: list[list[float]] | None = None,
        metadatas: list[dict[str, Any]] | None = None,
        collection_name: str | None = None,
    ) -> UpsertResult:
        """Add texts to a tenant-scoped collection."""
        tenant_id = self._tenant_id()
        resolved = (
            self._resolve(collection_name, tenant_id)
            if collection_name is not None
            else None
        )
        return await self._scoped_inner(tenant_id).add_texts(
            texts=texts,
            embeddings=embeddings,
            metadatas=metadatas,
            collection_name=resolved,
        )


__all__ = ["TenantVectorStoreDecorator"]
