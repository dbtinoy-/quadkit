"""Tenant-aware vector store decorators and collection resolvers."""

from __future__ import annotations

from quadkit.vector.tenancy.decorator import TenantVectorStoreDecorator
from quadkit.vector.tenancy.pinecone_namespace import PineconeNamespaceTenantResolver
from quadkit.vector.tenancy.resolver import TemplatedTenantCollectionResolver

__all__ = [
    "PineconeNamespaceTenantResolver",
    "TemplatedTenantCollectionResolver",
    "TenantVectorStoreDecorator",
]
