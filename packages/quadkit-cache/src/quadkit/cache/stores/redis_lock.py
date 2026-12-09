"""Redis lock store implementation"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
import time
from types import EllipsisType
from typing import (
    TYPE_CHECKING,
    Any,
    cast,
)
from uuid import uuid4

from quadkit.contracts.core import HealthCheckResult, HealthStatus
from quadkit.contracts.exceptions.components import (
    LockAcquisitionError,
    LockNotHeldError,
    LockOwnershipError,
)
from quadkit.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable

logger = get_logger(__name__)


class _RedisUnavailableError(Exception):
    """Placeholder exception when the optional Redis client is unavailable."""


redis: Any
RedisError: type[Exception]
try:
    # redis.asyncio is required because every client call is awaited.
    import redis.asyncio as _redis
    from redis.exceptions import RedisError as _RedisError

    redis = _redis
    RedisError = _RedisError
    HAS_REDIS = True
except ImportError:
    redis = None
    RedisError = _RedisUnavailableError
    HAS_REDIS = False


class _InvalidLockResponseError(RuntimeError):
    """Redis returned an unrecognized response after a possible mutation."""


def _ttl_milliseconds(ttl: int) -> int:
    if type(ttl) is not int or ttl <= 0 or ttl > (2**63 - 1) // 1000:
        raise ValueError("Lock TTL must be a positive integer number of seconds")
    return ttl * 1000


class RedisLockStore:
    """Redis implementation of LockStore with owner validation.

    Locks are stored as the value of the key and contain a `lock_id` of the
    form `<owner>:<uuid>`. Release and extend operations are executed via
    Lua scripts that compare-and-delete or compare-and-expire atomically.
    """

    # Lua scripts
    LUA_RELEASE_LOCK = """
        local cur = redis.call("GET", KEYS[1])
        if cur == false then
            return -1
        elseif cur == ARGV[1] then
            redis.call("DEL", KEYS[1])
            return 1
        else
            return 0
        end
        """

    LUA_EXTEND_LOCK = """
        local cur = redis.call("GET", KEYS[1])
        if cur == false then
            return -1
        elseif cur == ARGV[1] then
            redis.call("PEXPIRE", KEYS[1], ARGV[2])
            return 1
        else
            return 0
        end
        """

    def __init__(self, url: str = "", prefix: str = "", client: Any | None = None):
        self.url = url
        self.prefix = prefix
        self._client: Any | None = client

    async def _get_client(self) -> Any:
        """Lazy client initialization"""
        if self._client is not None:
            return self._client
        if not HAS_REDIS:
            raise ImportError(
                "Redis driver is required for Redis-based components. Install with: pip install redis>=4.6.0",
            )
        if self._client is None:
            if redis is None:
                raise RuntimeError("Redis module not available")
            # redis.from_url is untyped in our environment; ignore the untyped-call here
            self._client = redis.from_url(self.url, decode_responses=True)
        return self._client

    async def close(self) -> None:
        """Close the Redis client, releasing its connection pool."""
        if self._client is not None:
            close_fn = getattr(self._client, "aclose", None) or getattr(
                self._client, "close", None
            )
            if close_fn is not None:
                result = close_fn()
                if hasattr(result, "__await__"):
                    await result
            self._client = None

    def _key(self, key: str) -> str:
        """Apply prefix to key"""
        return f"{self.prefix}{key}" if self.prefix else key

    async def acquire(
        self,
        resource: str,
        ttl: int = 30,
        owner: str | EllipsisType = ...,
    ) -> str | None:
        """Acquire a lock.

        Args:
            resource: The resource to lock.
            ttl: Lock TTL in seconds.
            owner: Owner identifier (required).

        Returns:
            lock_id (str) on success, None on failure.
        """
        if owner is ...:
            raise ValueError(
                "owner parameter is required - use a string identifier for the lock owner"
            )

        if not isinstance(owner, str) or not owner:
            raise ValueError("owner must be a non-empty string")
        ttl_ms = _ttl_milliseconds(ttl)
        client = await self._get_client()

        owner_part = owner
        lock_id = f"{owner_part}:{uuid4().hex}"

        result = await cast(
            "Awaitable[Any]",
            client.set(self._key(f"lock:{resource}"), lock_id, px=ttl_ms, nx=True),
        )

        if result is True:
            logger.info("redis_lock.acquired")
            return lock_id
        if result is None or result is False:
            logger.info("redis_lock.contended")
            return None
        raise _InvalidLockResponseError(
            "Invalid lock acquire response; outcome unknown"
        )

    async def release(self, resource: str, lock_id: str) -> None:
        """Release a lock only if `lock_id` matches the current owner.

        Raises:
            LockNotHeldError: if the lock does not exist
            LockOwnershipError: if the lock is held by someone else
        """
        client = await self._get_client()
        res = await cast(
            "Awaitable[int]",
            client.eval(
                self.LUA_RELEASE_LOCK,
                1,
                self._key(f"lock:{resource}"),
                lock_id,
            ),
        )

        if type(res) is not int or res not in (-1, 0, 1):
            raise _InvalidLockResponseError(
                "Invalid lock release response; outcome unknown"
            )
        if res == -1:
            raise LockNotHeldError(resource)
        if res == 0:
            raise LockOwnershipError(resource)
        logger.info("redis_lock.released")

    async def extend(self, resource: str, lock_id: str, ttl: int) -> None:
        """Extend TTL of a lock only if `lock_id` matches the current owner.

        Raises:
            LockNotHeldError: if the lock does not exist
            LockOwnershipError: if the lock is held by someone else
        """
        ttl_ms = _ttl_milliseconds(ttl)
        client = await self._get_client()
        res = await cast(
            "Awaitable[int]",
            client.eval(
                self.LUA_EXTEND_LOCK,
                1,
                self._key(f"lock:{resource}"),
                lock_id,
                ttl_ms,
            ),
        )

        if type(res) is not int or res not in (-1, 0, 1):
            raise _InvalidLockResponseError(
                "Invalid lock extend response; outcome unknown"
            )
        if res == -1:
            raise LockNotHeldError(resource)
        if res == 0:
            raise LockOwnershipError(resource)
        logger.info("redis_lock.extended", ttl_ms=ttl_ms)

    async def is_locked(self, key: str) -> bool:
        """Check if a key is locked"""
        client = await self._get_client()
        res = await client.exists(self._key(f"lock:{key}"))
        if type(res) is not int or res not in (0, 1):
            raise _InvalidLockResponseError("Invalid lock presence response")
        return res == 1

    @asynccontextmanager
    async def locked(
        self,
        resource: str,
        ttl: int = 30,
        owner: str | None = None,
    ) -> Any:
        """Async context manager that acquires a lock and releases it on exit.

        Yields the `lock_id` string.

        When *owner* is omitted a unique per-acquisition owner is generated
        (the lock is single-tenant: only this context can release it).
        """
        effective_owner = owner if owner is not None else uuid4().hex
        lock_id = await self.acquire(resource, ttl=ttl, owner=effective_owner)
        if lock_id is None:
            raise LockAcquisitionError(resource, "Resource is already locked")

        try:
            yield lock_id
        finally:
            try:
                await self.release(resource, lock_id)
            except LockNotHeldError:
                # Expiry does not imply the protected work was fenced.
                logger.warning("redis_lock.release_after_expiry")
            except _InvalidLockResponseError:
                raise
            except (
                ConnectionError,
                OSError,
                TimeoutError,
                RuntimeError,
                RedisError,
            ) as exc:
                logger.warning(
                    "redis_lock.release_failed", error_type=type(exc).__name__
                )

    async def health_check(self, timeout: float = 5.0) -> HealthCheckResult:
        """Check the health of the lock store"""
        start_time = time.monotonic()
        try:
            client = await self._get_client()

            await cast("Awaitable[Any]", client.ping())
            duration_ms = (time.monotonic() - start_time) * 1000
            return HealthCheckResult(
                component="lock_store",
                status=HealthStatus.HEALTHY,
                message="Redis lock store is healthy",
                details={
                    "driver": "redis",
                },
                duration_ms=duration_ms,
                checked_at=datetime.now(UTC),
            )
        except ImportError:
            # Driver not installed — propagate; reporting "unhealthy"
            # would mask a deployment error.
            raise
        except (ConnectionError, OSError, TimeoutError, RuntimeError, RedisError) as e:
            duration_ms = (time.monotonic() - start_time) * 1000
            logger.error(
                "Redis lock store health check failed", error_type=type(e).__name__
            )
            return HealthCheckResult(
                component="lock_store",
                status=HealthStatus.UNHEALTHY,
                message="Redis lock store unhealthy",
                error=type(e).__name__,
                details={
                    "driver": "redis",
                },
                duration_ms=duration_ms,
                checked_at=datetime.now(UTC),
            )
