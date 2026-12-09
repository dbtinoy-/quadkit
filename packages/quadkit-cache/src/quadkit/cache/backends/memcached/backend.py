"""
Memcached cache backend implementation.

This module provides a cache backend for Memcached that follows the same
pattern as other backends, ensuring consistency across the framework.
"""

from __future__ import annotations

import contextlib
from typing import Any

try:
    import pymemcache
    from pymemcache import Client as AsyncMemcachedClient
    from pymemcache.client.base import (
        Client as MemcachedClient,
    )
except ImportError:
    pymemcache = None
    MemcachedClient = None
    AsyncMemcachedClient = None

from quadkit.cache.config import CacheOperationConfig, default_cache_config
from quadkit.cache.types import CacheMetrics
from quadkit.contracts import CacheBackendProtocol
from quadkit.contracts.core import HealthCheckResult, HealthStatus
from quadkit.contracts.infra.cache.exceptions import CacheError, CacheWriteError
from quadkit.logging import get_logger
from quadkit.result import Err, Ok, Result
from quadkit.serialization import dumps, loads

logger = get_logger(__name__)


def _decode(raw: Any) -> Any:
    """Turn a value read back from memcached into the object that was stored.

    Values are written with :func:`quadkit.serialization.dumps`, so they come
    back as bytes. Older entries -- and anything a non-quadkit client wrote --
    may be plain bytes that are not valid serialized data; those are returned as
    decoded text rather than raising, so a mixed store degrades instead of
    failing the read.
    """
    if isinstance(raw, bytes | bytearray):
        try:
            return loads(bytes(raw))
        except Exception:  # noqa: BLE001 — foreign value, fall back to text
            with contextlib.suppress(UnicodeDecodeError):
                return bytes(raw).decode("utf-8")
            return bytes(raw)
    return raw


class MemcachedCacheBackend(CacheBackendProtocol):
    """
    Memcached cache backend implementation.

    This backend provides Memcached-based distributed caching with TTL support.
    Unlike memory and Redis backends, this is implemented directly since
    the core infrastructure layer doesn't provide a Memcached driver.
    """

    def __init__(
        self,
        servers: list[str],
        config: CacheOperationConfig | None = None,
    ):
        """
        Initialize the Memcached cache backend.

        Args:
            servers: List of Memcached server addresses (e.g., ["localhost:11211"]).
            config: Cache configuration. If None, uses default configuration.

        Raises:
            ImportError: If pymemcache is not installed.
        """
        # Allow tests to patch or set the underlying client even when the
        # optional dependency is not installed. We don't raise here so unit
        # tests can inject a mock AsyncMemcachedClient via `backend._client`.
        self.config = config or default_cache_config()
        self.servers = servers
        self._servers = servers
        self._client: AsyncMemcachedClient | None = None
        self._metrics = CacheMetrics()

    async def _get_client(self) -> AsyncMemcachedClient:
        """Lazy client initialization."""
        if self._client is None:
            # Use the first server for now - could be enhanced to support multiple
            host, port = self._servers[0].split(":")
            self._client = AsyncMemcachedClient(host, int(port))
        return self._client

    async def get(self, key: str) -> Result[Any | None, CacheError]:
        """Get a value from the cache.

        Args:
            key: The cache key to retrieve.

        Returns:
            ``Ok(None)`` when the key is absent, ``Ok(value)`` when present,
            ``Err(CacheError)`` when the store could not be reached.

        A miss and a failure are different answers: a miss is a normal cache
        behaviour, a failure is something the caller may want to count or
        surface. Collapsing both to ``None`` -- as this backend did -- makes
        "the cache is down" indistinguishable from "the key is not cached".
        """
        try:
            client = (
                self._client if self._client is not None else await self._get_client()
            )
            prefixed_key = self.config.make_key(key)
            raw = await client.get(prefixed_key)

            if raw is None:
                await self._metrics.record_miss()
                return Ok(None)

            await self._metrics.record_hit()
            return Ok(_decode(raw))
        except Exception as e:  # noqa: BLE001 — any backend failure becomes Err(CacheError), never a raw exception
            await self._metrics.record_error()
            logger.warning("Memcached get failed for key '%s': %s", key, e)
            return Err(CacheWriteError(key, type(e).__name__))

    async def set(
        self, key: str, value: Any, ttl: int | None = None
    ) -> Result[None, CacheError]:
        """Set a value in the cache with optional TTL.

        Values are serialized with ``quadkit.serialization``, the same round-trip
        every other cache backend and the rest of the framework uses. This
        backend previously did ``str(value).encode()`` for anything that was not
        a str or a number, so a list came back as its Python repr -- ``"[1, 2]"``
        -- rather than as a list. That is not a cache miss; it is silent data
        corruption on read, which no caller can detect.

        Args:
            key: The cache key to set.
            value: The value to cache.
            ttl: Time to live in seconds. If None, uses default TTL.

        Returns:
            ``Ok(None)`` on success, ``Err(CacheError)`` when the store refused
            or could not be reached.
        """
        try:
            client = (
                self._client if self._client is not None else await self._get_client()
            )
            prefixed_key = self.config.make_key(key)
            effective_ttl = ttl or self.config.default_ttl

            # dumps() returns bytes, which is what pymemcache wants.
            payload = dumps(value)

            stored = await client.set(prefixed_key, payload, expire=effective_ttl or 0)
            if not stored:
                await self._metrics.record_error()
                logger.warning("Memcached set refused for key '%s'", key)
                return Err(CacheWriteError(key, "set_refused"))
            await self._metrics.record_set()
            return Ok(None)
        except Exception as e:  # noqa: BLE001 — any backend failure becomes Err(CacheError), never a raw exception
            await self._metrics.record_error()
            logger.warning("Memcached set failed for key '%s': %s", key, e)
            return Err(CacheWriteError(key, type(e).__name__))

    async def delete(self, key: str) -> Result[bool, CacheError]:
        """Delete a value from the cache.

        Args:
            key: The cache key to delete.

        Returns:
            ``Ok(True)`` if a key was removed, ``Ok(False)`` if there was
            nothing to remove, ``Err(CacheError)`` when the store failed.

        ``pymemcache`` answers a delete with a bool that does not distinguish
        "absent" from "could not connect" in every driver version, so a failed
        delete is reported as an error rather than as ``False``.
        """
        try:
            client = (
                self._client if self._client is not None else await self._get_client()
            )
            prefixed_key = self.config.make_key(key)
            removed = bool(await client.delete(prefixed_key))
            if removed:
                await self._metrics.record_delete()
            return Ok(removed)
        except Exception as e:  # noqa: BLE001 — any backend failure becomes Err(CacheError), never a raw exception
            await self._metrics.record_error()
            logger.warning("Memcached delete failed for key '%s': %s", key, e)
            return Err(CacheWriteError(key, type(e).__name__))

    async def exists(self, key: str) -> Result[bool, CacheError]:
        """Check if a key exists in the cache.

        Args:
            key: The cache key to check.

        Returns:
            ``Ok(True)``/``Ok(False)`` for a live/absent key, ``Err(CacheError)``
            when the store could not be reached.
        """
        try:
            client = (
                self._client if self._client is not None else await self._get_client()
            )
            prefixed_key = self.config.make_key(key)
            raw = await client.get(prefixed_key)
            return Ok(raw is not None)
        except Exception as e:  # noqa: BLE001 — any backend failure becomes Err(CacheError), never a raw exception
            await self._metrics.record_error()
            logger.warning("Memcached exists check failed for key '%s': %s", key, e)
            return Err(CacheWriteError(key, type(e).__name__))

    async def clear(self) -> Result[None, CacheError]:
        """Report that a scoped clear is not possible on this backend.

        Memcached keeps no key index: keys live in a hash table that clients
        cannot enumerate, and ``flush_all`` drops the entire server, including
        the entries of every other application pointed at it. A backend-level
        clear is therefore all-or-nothing, and this backend refuses.

        Refusing is the defensible answer. The alternative -- returning ``False``
        as this method did -- makes a caller that checks only for an error treat
        a no-op as a successful invalidation, and silently serve stale data.
        An ``Err`` cannot be mistaken for success, and it says why.

        Callers that need invalidation under memcached should ``delete`` the
        keys they know they wrote, or isolate applications on separate servers.
        """
        return Err(
            CacheWriteError(
                key="*",
                reason="clear_not_supported: memcached has no key enumeration, "
                "so a namespace-scoped clear cannot be honoured",
            )
        )

    async def get_many(self, keys: list[str]) -> Result[dict[str, Any], CacheError]:
        """
        Get multiple values from the cache.

        Args:
            keys: List of cache keys to retrieve.

        Returns:
            Dictionary mapping keys to their values (missing keys omitted).
        """
        try:
            client = (
                self._client if self._client is not None else await self._get_client()
            )
            prefixed_keys = [self.config.make_key(key) for key in keys]
            result_with_prefixes = await client.get_multi(prefixed_keys)

            # Convert back to original keys, using the same deserialization
            # as get(): anything written by set()/set_many() must read back as
            # the value that was stored, not as its serialized bytes.
            result = {}
            for prefixed_key, raw_value in result_with_prefixes.items():
                original_key = self.config.strip_prefix(prefixed_key)
                result[original_key] = _decode(raw_value)

            # Update metrics
            found_count = len(result)
            total_count = len(keys)
            await self._metrics.record_hit(found_count)
            await self._metrics.record_miss(total_count - found_count)
        except Exception as e:  # noqa: BLE001 — any backend failure becomes Err(CacheError), never a raw exception
            self._metrics.errors += 1
            logger.warning("Memcached get_many failed: %s", e)
            return Err(CacheWriteError(key="get_many", reason=type(e).__name__))
        else:
            return Ok(result)

    async def set_many(
        self, items: dict[str, Any], ttl: int | None = None
    ) -> Result[None, CacheError]:
        """
        Set multiple values in the cache.

        Args:
            items: Dictionary of key-value pairs to cache.
            ttl: Time to live in seconds for all items.

        Returns:
            True if all items were set successfully, False otherwise.
        """
        try:
            client = (
                self._client if self._client is not None else await self._get_client()
            )
            effective_ttl = ttl or self.config.default_ttl

            # Prepare items for Memcached, with the same serialization get()
            # and get_many() decode.
            memcached_items = {}
            for key, value in items.items():
                prefixed_key = self.config.make_key(key)
                memcached_items[prefixed_key] = dumps(value)

            refused = await client.set_multi(memcached_items, expire=effective_ttl or 0)
            if refused:
                await self._metrics.record_error()
                logger.warning("Memcached set_many refused for %d key(s)", len(refused))
                return Err(CacheWriteError(key="set_many", reason="set_multi_refused"))
            await self._metrics.record_set(len(items))
            return Ok(None)
        except Exception as e:  # noqa: BLE001 — any backend failure becomes Err(CacheError), never a raw exception
            await self._metrics.record_error()
            logger.warning("Memcached set_many failed: %s", e)
            return Err(CacheWriteError(key="set_many", reason=type(e).__name__))

    async def delete_many(self, keys: list[str]) -> Result[int, CacheError]:
        """Delete several values from the cache.

        Args:
            keys: List of cache keys to delete.

        Returns:
            ``Ok(n)`` with the number of keys actually removed. A key that was
            not present is not an error -- deleting an already-absent key is a
            normal, idempotent outcome -- so the count is the result rather
            than a bool that conflates "absent" with "failed".
        """
        try:
            client = (
                self._client if self._client is not None else await self._get_client()
            )

            # Memcached has no delete_multi, so this is one command per key.
            removed = 0
            for key in keys:
                if await client.delete(self.config.make_key(key)):
                    removed += 1

            if removed:
                await self._metrics.record_delete(removed)
            return Ok(removed)
        except Exception as e:  # noqa: BLE001 — any backend failure becomes Err(CacheError), never a raw exception
            await self._metrics.record_error()
            logger.warning("Memcached delete_many failed: %s", e)
            return Err(CacheWriteError(key="delete_many", reason=type(e).__name__))

    async def delete_pattern(self, pattern: str) -> Result[int, CacheError]:
        """Report that pattern deletion is not possible on this backend.

        Memcached has no key enumeration, so a pattern cannot be resolved to a
        set of keys to delete.

        This used to log a warning and return ``0``. ``0`` is what a successful
        deletion of nothing looks like, so a caller that invalidates by pattern
        -- ``delete_pattern("user:42:*")`` after a profile update -- saw
        success, kept its caches populated, and served stale data until TTL.
        An error cannot be mistaken for that.

        Args:
            pattern: Glob pattern (not supported by Memcached).

        Returns:
            Always ``Err(CacheError)``: the operation cannot be honoured.
        """
        logger.warning(
            "delete_pattern is not supported by Memcached (pattern: '%s'). "
            "Use tag-based invalidation or switch to Redis.",
            pattern,
        )
        return Err(
            CacheWriteError(
                key=pattern,
                reason="delete_pattern_not_supported: memcached has no key "
                "enumeration, so stale entries cannot be invalidated by pattern",
            )
        )

    def get_stats(self) -> dict[str, int | float | str] | None:
        """Return counters; Memcached does not expose portable key counts."""
        return {
            "hits": self._metrics.hits,
            "misses": self._metrics.misses,
            "evictions": 0,
            "entries": 0,
        }

    def reset_stats(self) -> None:
        """Reset local counters without deleting Memcached values."""
        self._metrics.reset()

    async def health_check(self, timeout: float = 5.0) -> HealthCheckResult:
        """
        Perform a health check on the cache backend.

        Returns:
            Structured health check result.
        """
        try:
            client = (
                self._client if self._client is not None else await self._get_client()
            )
            # Try a simple operation to test connectivity
            test_key = f"{self.config.key_prefix}health_check_test"
            test_result = await client.set(test_key, b"test", expire=10)
            if test_result:
                await client.delete(test_key)

            return HealthCheckResult(
                component="cache:memcached",
                status=HealthStatus.HEALTHY,
                details={
                    "backend": "memcached",
                    "servers": self._servers,
                    "metrics": await self._metrics.to_dict(),
                    "config": {
                        "default_ttl": self.config.default_ttl,
                        "key_prefix": self.config.key_prefix,
                    },
                },
            )
        except Exception as e:  # noqa: BLE001 — exception boundary: log error_type, then map to a typed error
            logger.error("Memcached health check failed", error_type=type(e).__name__)
            return HealthCheckResult(
                component="cache:memcached",
                status=HealthStatus.UNHEALTHY,
                error=type(e).__name__,
                details={
                    "backend": "memcached",
                    "servers": self._servers,
                    "metrics": await self._metrics.to_dict(),
                },
            )
