"""Cache protocols."""

from __future__ import annotations

from quadkit.contracts.core.serialization import AsyncStringSerializerProtocol
from quadkit.contracts.infra.cache.exceptions import (
    CacheError,
    CacheKeyNotFoundError,
    CacheWriteError,
)
from quadkit.contracts.infra.cache.protocols import (
    AtomicCacheBackendProtocol,
    CacheAdminProtocol,
    CacheBackendProtocol,
    CacheHealthCheckerProtocol,
    CacheKeyBuilderProtocol,
    CacheProtectionStrategyProtocol,
    CacheProviderProtocol,
    CompareAndSwapCacheBackendProtocol,
)

__all__ = [
    "AsyncStringSerializerProtocol",
    "AtomicCacheBackendProtocol",
    "CacheAdminProtocol",
    "CacheBackendProtocol",
    "CacheError",
    "CacheHealthCheckerProtocol",
    "CacheKeyBuilderProtocol",
    "CacheKeyNotFoundError",
    "CacheProtectionStrategyProtocol",
    "CacheProviderProtocol",
    "CacheWriteError",
    "CompareAndSwapCacheBackendProtocol",
]
