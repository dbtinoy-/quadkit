"""
Redis cache backend implementation using the centralized StateStoreProtocol protocol.

This module provides a cache backend that wraps the StateStoreProtocol
protocol, ensuring DRY compliance and consistency.
"""

from __future__ import annotations

from typing import Any, cast

from quadkit.cache._redis_glob import escape_redis_glob
from quadkit.cache.backends.memory_state import _validate_ttl
from quadkit.cache.config import CacheOperationConfig, default_cache_config
from quadkit.cache.hooks import CacheEntryEvictedHook, CacheHitHook, CacheMissHook
from quadkit.cache.types import CacheMetrics
from quadkit.contracts import CacheBackendProtocol
from quadkit.contracts.core import (
    HealthCheckResult,
    HealthStatus,
    HookRegistryProtocol,
)
from quadkit.contracts.infra import StateStoreProtocol
from quadkit.contracts.infra.cache.exceptions import CacheError, CacheWriteError
from quadkit.contracts.infra.state import (
    AtomicStateStoreProtocol,
    CompareAndSwapStateStoreProtocol,
)
from quadkit.logging import get_logger
from quadkit.result import Err, Ok, Result

logger = get_logger(__name__)


class RedisCacheBackend(CacheBackendProtocol):
    """
    Redis cache backend using StateStoreProtocol protocol.

    This backend provides Redis-based distributed caching with TTL support
    by wrapping the standardized StateStoreProtocol protocol.
    """

    def __init__(
        self,
        store: StateStoreProtocol,
        config: CacheOperationConfig | None = None,
        hooks: HookRegistryProtocol | None = None,
    ):
        """
        Initialize the Redis cache backend.

        Args:
            store: StateStoreProtocol implementation for key-value operations.
            config: Cache configuration. If None, uses default configuration.
            hooks: Optional hook registry for lifecycle emission.
        """
        self.config = config or default_cache_config()
        self._store = store
        self._metrics = CacheMetrics()
        self._evictions = 0
        self._hooks = hooks

    def get_underlying_client(self) -> Any | None:
        """Return the underlying Redis client for app.state integration.

        Returns the Redis client from the underlying StateStore, or None if
        not available (e.g., not a Redis backend).
        """
        if hasattr(self._store, "_client"):
            return self._store._client
        return None

    async def _emit_action(self, hook_name: str, payload: object) -> None:
        """Emit a cache action hook when a registry is available."""
        if self._hooks is None:
            return

        await self._hooks.call_action(hook_name, payload=payload)

    async def get(self, key: str) -> Result[Any | None, CacheError]:
        """
        Get a value from the cache.

        Args:
            key: The cache key to retrieve.

        Returns:
            Ok(value) if found, Ok(None) if not found, Err(CacheError) on failure.
        """
        try:
            prefixed_key = self.config.make_key(key)
            value = await self._store.get(prefixed_key)
            if value is None:
                await self._metrics.record_miss()
                await self._emit_action(
                    "cache.miss",
                    CacheMissHook(key=key, backend="redis"),
                )
                return Ok(None)

            await self._metrics.record_hit()
            await self._emit_action(
                "cache.hit",
                CacheHitHook(key=key, backend="redis"),
            )
            return Ok(value)
        except Exception as e:  # noqa: BLE001 — any backend failure becomes Err(CacheError), never a raw exception
            await self._metrics.record_error()
            logger.warning("Redis get failed", error_type=type(e).__name__)
            return Err(CacheWriteError("<redacted>", type(e).__name__))

    async def set(
        self, key: str, value: Any, ttl: int | None = None
    ) -> Result[None, CacheError]:
        """
        Set a value in the cache with optional TTL.

        Args:
            key: The cache key to set.
            value: The value to cache.
            ttl: Time to live in seconds. If None, uses default TTL.

        Returns:
            Ok(None) if successful, Err(CacheError) on failure.
        """
        try:
            prefixed_key = self.config.make_key(key)
            effective_ttl = ttl if ttl is not None else self.config.default_ttl
            _validate_ttl(effective_ttl)
            result = await cast("Any", self._store).set(
                prefixed_key, value, effective_ttl
            )
            if result is not None:
                raise RuntimeError("Invalid state write acknowledgement")
            await self._metrics.record_set()
            return Ok(None)
        except Exception as e:  # noqa: BLE001 — any backend failure becomes Err(CacheError), never a raw exception
            await self._metrics.record_error()
            logger.warning("Redis set failed", error_type=type(e).__name__)
            return Err(CacheWriteError("<redacted>", type(e).__name__))

    async def set_if_absent(
        self, key: str, value: Any, ttl: int | None = None
    ) -> Result[bool, CacheError]:
        """Atomically insert through a state store with explicit NX support."""
        if not isinstance(self._store, AtomicStateStoreProtocol):
            return Err(CacheError("State store does not support atomic insertion"))
        try:
            inserted = await self._store.set_if_absent(
                self.config.make_key(key), value, ttl
            )
            if type(inserted) is not bool:
                return Err(
                    CacheError(
                        "Invalid atomic cache insertion outcome; outcome unknown"
                    )
                )
            return Ok(inserted)
        except Exception as exc:  # noqa: BLE001 — backend failures must not be reported as a successful claim
            logger.warning("cache_atomic_insert_failed", error_type=type(exc).__name__)
            return Err(CacheError("Atomic cache insertion failed; outcome unknown"))

    @property
    def supports_conditional_mutations(self) -> bool:
        """Whether the configured state store implements conditional mutation."""
        return isinstance(self._store, CompareAndSwapStateStoreProtocol)

    async def compare_and_set(
        self, key: str, expected: str, value: Any, ttl: int | None = None
    ) -> Result[bool, CacheError]:
        """Replace only a matching value; TTL None means no expiry."""
        if not isinstance(self._store, CompareAndSwapStateStoreProtocol):
            return Err(CacheError("State store does not support conditional mutation"))
        try:
            changed = await self._store.compare_and_set(
                self.config.make_key(key), expected, value, ttl
            )
            if type(changed) is not bool:
                return Err(
                    CacheError(
                        "Invalid conditional cache operation outcome; outcome unknown"
                    )
                )
            return Ok(changed)
        except Exception as exc:  # noqa: BLE001 — mutation may have succeeded; do not report a mismatch
            logger.warning(
                "cache_conditional_set_failed", error_type=type(exc).__name__
            )
            return Err(CacheError("Conditional cache mutation failed; outcome unknown"))

    async def compare_and_delete(
        self, key: str, expected: str
    ) -> Result[bool, CacheError]:
        """Delete only a matching value, or fail closed."""
        if not isinstance(self._store, CompareAndSwapStateStoreProtocol):
            return Err(CacheError("State store does not support conditional mutation"))
        try:
            changed = await self._store.compare_and_delete(
                self.config.make_key(key), expected
            )
            if type(changed) is not bool:
                return Err(
                    CacheError(
                        "Invalid conditional cache operation outcome; outcome unknown"
                    )
                )
            return Ok(changed)
        except Exception as exc:  # noqa: BLE001 — mutation may have succeeded; do not report a mismatch
            logger.warning(
                "cache_conditional_delete_failed", error_type=type(exc).__name__
            )
            return Err(CacheError("Conditional cache mutation failed; outcome unknown"))

    async def delete(self, key: str) -> Result[bool, CacheError]:
        """
        Delete a value from the cache.

        Args:
            key: The cache key to delete.

        Returns:
            Ok(True) if deleted, Ok(False) if not found, Err(CacheError) on failure.
        """
        try:
            prefixed_key = self.config.make_key(key)
            exists = await self._store.delete(prefixed_key)
            if type(exists) is not bool:
                raise RuntimeError("Invalid state delete acknowledgement")
            if exists:
                self._evictions += 1
                await self._metrics.record_delete()
                await self._emit_action(
                    "cache.evicted",
                    CacheEntryEvictedHook(key=key, backend="redis"),
                )
                return Ok(True)
            return Ok(False)
        except Exception as e:  # noqa: BLE001 — any backend failure becomes Err(CacheError), never a raw exception
            await self._metrics.record_error()
            logger.warning("Redis delete failed", error_type=type(e).__name__)
            return Err(CacheWriteError("<redacted>", type(e).__name__))

    async def exists(self, key: str) -> Result[bool, CacheError]:
        """
        Check if a key exists in the cache.

        Args:
            key: The cache key to check.

        Returns:
            Ok(True) if exists, Ok(False) otherwise, Err(CacheError) on failure.
        """
        try:
            prefixed_key = self.config.make_key(key)
            exists = await self._store.exists(prefixed_key)
            if type(exists) is not bool:
                raise RuntimeError("Invalid state exists acknowledgement")
            return Ok(exists)
        except Exception as e:  # noqa: BLE001 — any backend failure becomes Err(CacheError), never a raw exception
            await self._metrics.record_error()
            logger.warning("Redis exists check failed", error_type=type(e).__name__)
            return Err(CacheWriteError("<redacted>", type(e).__name__))

    async def _matching_keys(self, pattern: str) -> list[str]:
        """Collect and validate a scoped scan before performing any deletes."""
        prefix = self.config.key_prefix
        if not isinstance(prefix, str) or not prefix:
            raise ValueError("A nonempty cache key prefix is required")
        if not isinstance(pattern, str):
            raise TypeError("pattern must be a string")
        scanner = getattr(self._store, "keys", None)
        if not callable(scanner):
            raise TypeError("State store does not support key enumeration")
        values = await scanner(escape_redis_glob(prefix) + ":" + pattern)
        if not isinstance(values, (list, tuple)) or any(
            not isinstance(key, str) or not key.startswith(prefix + ":")
            for key in values
        ):
            raise RuntimeError("Invalid cache scan response")
        return list(dict.fromkeys(values))

    async def _delete_scanned(self, keys: list[str]) -> int:
        count = 0
        for key in keys:
            deleted = await self._store.delete(key)
            if type(deleted) is not bool:
                raise RuntimeError("Invalid state delete acknowledgement")
            if deleted:
                count += 1
                await self._emit_action(
                    "cache.evicted",
                    CacheEntryEvictedHook(
                        key=self.config.strip_prefix(key), backend="redis"
                    ),
                )
        self._evictions += count
        await self._metrics.record_delete(count)
        return count

    async def clear(self) -> Result[None, CacheError]:
        """Delete scanned keys in the configured nonempty cache namespace."""
        try:
            await self._delete_scanned(await self._matching_keys("*"))
            return Ok(None)
        except Exception as e:  # noqa: BLE001 — partial deletes are possible
            await self._metrics.record_error()
            logger.warning("Redis clear failed", error_type=type(e).__name__)
            return Err(CacheWriteError("*", type(e).__name__))

    async def get_many(self, keys: list[str]) -> Result[dict[str, Any], CacheError]:
        """
        Get multiple values from the cache.

        Args:
            keys: List of cache keys to retrieve.

        Returns:
            Ok(dict) mapping found keys to values, Err(CacheError) on failure.
        """
        try:
            prefixed_keys = list(
                dict.fromkeys(self.config.make_key(key) for key in keys)
            )
            result_with_prefixes = await self._store.get_many(prefixed_keys)
            if not isinstance(result_with_prefixes, dict) or not set(
                result_with_prefixes
            ).issubset(prefixed_keys):
                raise RuntimeError("Invalid state bulk read response")

            result = {
                self.config.strip_prefix(key): value
                for key, value in result_with_prefixes.items()
            }
            await self._metrics.record_hit(len(result))
            await self._metrics.record_miss(len(prefixed_keys) - len(result))

            return Ok(result)
        except Exception as e:  # noqa: BLE001 — any backend failure becomes Err(CacheError), never a raw exception
            await self._metrics.record_error()
            logger.warning("Redis get_many failed", error_type=type(e).__name__)
            return Err(CacheWriteError("batch", type(e).__name__))

    async def set_many(
        self, items: dict[str, Any], ttl: int | None = None
    ) -> Result[None, CacheError]:
        """
        Set multiple values sequentially using the state store.

        Args:
            items: Dictionary of key-value pairs to cache.
            ttl: Time to live in seconds for all items.

        Returns:
            Ok(None) if all items set successfully, Err(CacheError) on failure.
        """
        try:
            effective_ttl = ttl if ttl is not None else self.config.default_ttl
            _validate_ttl(effective_ttl)
            # Use StateStoreProtocol, not a raw client pipeline: the latter may
            # bypass serialization, key prefixes and response validation.
            entries = [
                (self.config.make_key(key), value) for key, value in items.items()
            ]
            for prefixed_key, value in entries:
                result = await cast("Any", self._store).set(
                    prefixed_key, value, effective_ttl
                )
                if result is not None:
                    raise RuntimeError("Invalid state write acknowledgement")

            await self._metrics.record_set(len(items))
            return Ok(None)
        except Exception as e:  # noqa: BLE001 — any backend failure becomes Err(CacheError), never a raw exception
            await self._metrics.record_error()
            logger.warning("Redis set_many failed", error_type=type(e).__name__)
            return Err(CacheWriteError("batch", type(e).__name__))

    async def delete_many(self, keys: list[str]) -> Result[int, CacheError]:
        """
        Delete multiple values sequentially using the state store.

        Args:
            keys: List of cache keys to delete.

        Returns:
            Ok(count) of deleted keys, Err(CacheError) on failure.
        """
        try:
            entries = [(key, self.config.make_key(key)) for key in keys]
            count = 0
            for key, prefixed_key in entries:
                deleted = await self._store.delete(prefixed_key)
                if type(deleted) is not bool:
                    raise RuntimeError("Invalid state delete acknowledgement")
                if deleted:
                    count += 1
                    await self._emit_action(
                        "cache.evicted", CacheEntryEvictedHook(key=key, backend="redis")
                    )

            self._evictions += count
            await self._metrics.record_delete(count)
            return Ok(count)
        except Exception as e:  # noqa: BLE001 — any backend failure becomes Err(CacheError), never a raw exception
            await self._metrics.record_error()
            logger.warning("Redis delete_many failed", error_type=type(e).__name__)
            return Err(CacheWriteError("batch", type(e).__name__))

    async def delete_pattern(self, pattern: str) -> Result[int, CacheError]:
        """Delete matching keys in the configured nonempty cache namespace.

        SCAN and subsequent deletes are not a snapshot or an atomic operation.
        """
        try:
            return Ok(await self._delete_scanned(await self._matching_keys(pattern)))
        except Exception as e:  # noqa: BLE001 — partial deletes are possible
            await self._metrics.record_error()
            logger.warning("Redis delete_pattern failed", error_type=type(e).__name__)
            return Err(CacheWriteError("<redacted>", type(e).__name__))

    def get_stats(self) -> dict[str, int | float | str] | None:
        """Return backend statistics for the admin dashboard.

        Returns:
            Dict with ``hits``, ``misses``, ``evictions``, and ``entries``
            counts, or None when statistics are unavailable.
        """
        return {
            "hits": self._metrics.hits,
            "misses": self._metrics.misses,
            "evictions": self._evictions,
            "entries": 0,
        }

    def reset_stats(self) -> None:
        """Reset counters without deleting Redis values."""
        self._metrics.reset()
        self._evictions = 0

    async def health_check(self, timeout: float = 5.0) -> HealthCheckResult:
        """
        Perform a health check on the cache backend.

        Returns:
            Structured health check result.
        """
        try:
            store_health = await cast("Any", self._store).health_check()
            is_healthy = store_health.is_healthy()

            return HealthCheckResult(
                component="cache:redis",
                status=HealthStatus.HEALTHY if is_healthy else HealthStatus.UNHEALTHY,
                details={
                    "backend": "redis",
                    "store_health": store_health,
                    "metrics": await self._metrics.to_dict(),
                    "config": {
                        "default_ttl": self.config.default_ttl,
                        "key_prefix": self.config.key_prefix,
                    },
                },
            )
        except Exception as e:  # noqa: BLE001 — exception boundary: log error_type, then map to a typed error
            logger.error("Redis health check failed", error_type=type(e).__name__)
            return HealthCheckResult(
                component="cache:redis",
                status=HealthStatus.UNHEALTHY,
                error=type(e).__name__,
                details={
                    "backend": "redis",
                    "metrics": await self._metrics.to_dict(),
                },
            )
