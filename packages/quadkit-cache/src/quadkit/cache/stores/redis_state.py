"""Redis state store implementation"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import time
from typing import TYPE_CHECKING, Any, cast
from uuid import UUID
import warnings

# redis-py 7.x creates internal `_send_packed_command` coroutines during
# connection establishment that may not be awaited when the connection fails
# (e.g. startup race condition).  This is a known upstream issue; suppress
# the spurious RuntimeWarning so it doesn't pollute application logs.
warnings.filterwarnings(
    "ignore",
    message="coroutine 'AbstractConnection._send_packed_command' was never awaited",
    category=RuntimeWarning,
)

from quadkit.contracts.core import HealthCheckResult, HealthStatus
from quadkit.logging import get_logger

logger = get_logger(__name__)

_COMPARE_AND_SET = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
if ARGV[3] == '' then
    redis.call('SET', KEYS[1], ARGV[2])
else
    redis.call('SET', KEYS[1], ARGV[2], 'EX', ARGV[3])
end
return 1
"""
_COMPARE_AND_DELETE = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
return redis.call('DEL', KEYS[1])
"""

RedisError: type[Exception] = Exception
ResponseError: type[Exception] = Exception
redis: Any = None
try:
    import redis.asyncio as _redis
    from redis.exceptions import (
        RedisError as _RedisError,
    )
    from redis.exceptions import (
        ResponseError as _ResponseError,
    )

    redis = _redis
    RedisError = _RedisError
    ResponseError = _ResponseError
    HAS_REDIS = True
except ImportError as e:
    redis = None
    RedisError = Exception
    ResponseError = Exception
    HAS_REDIS = False
    logger.debug("Redis package not available: ", error_type=type(e).__name__)
except (AttributeError, TypeError, RuntimeError):
    # Unexpected error importing Redis - disable Redis integration and log the error
    redis = None
    RedisError = Exception
    ResponseError = Exception
    HAS_REDIS = False
    logger.error("Unexpected error importing redis module")


from quadkit.cache._redis_glob import escape_redis_glob
from quadkit.contracts import (
    StateStoreProtocol,
)
from quadkit.serialization import (
    dumps,
    loads,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable


class RedisDriver:
    """Shared Redis connection logic"""

    def __init__(self, url: str = "", prefix: str = "", client: Any | None = None):
        self.url = url
        self.prefix = prefix
        self._client: Any | None = client

    async def _get_client(self) -> Any:
        """Lazy client initialization with connection health checks."""
        if self._client is not None:
            return self._client
        if not HAS_REDIS:
            raise ImportError(
                "Redis driver is required for Redis-based components. Install with: pip install redis>=4.6.0",
            )
        if self._client is None:
            from_url_fn = redis.from_url
            self._client = cast(
                "Any",
                from_url_fn(
                    self.url,
                    decode_responses=True,
                    socket_timeout=5.0,
                    socket_connect_timeout=5.0,
                    socket_keepalive=True,
                    health_check_interval=30,
                    retry_on_timeout=True,
                ),
            )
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

    def _json_encoder(self, obj: Any) -> Any:
        """Enhanced JSON encoder for Python types."""

        if isinstance(obj, datetime):
            return obj.isoformat()
        if isinstance(obj, UUID):
            return str(obj)
        if hasattr(obj, "__dict__"):
            return obj.__dict__
        return str(obj)


def _conditional_result(result: Any) -> bool:
    """Reject unexpected driver responses instead of inventing an outcome."""
    if type(result) is not int or result not in (0, 1):
        raise RuntimeError("Invalid Redis conditional operation outcome")
    return result == 1


def _validate_ttl(ttl: int | None) -> None:
    if ttl is not None and (type(ttl) is not int or ttl <= 0):
        raise ValueError("TTL must be a positive integer")


def _redis_boolean(result: Any) -> bool:
    if type(result) is bool:
        return result
    if type(result) is int and result in (0, 1):
        return result == 1
    raise RuntimeError("Invalid Redis operation acknowledgement; outcome unknown")


class RedisStateStore(RedisDriver, StateStoreProtocol):
    """Redis implementation of StateStoreProtocol"""

    async def get(self, key: str) -> Any | None:
        """Get a value by key"""
        client = await self._get_client()
        val = await client.get(self._key(key))
        return loads(val) if val is not None else None

    async def set(self, key: str, value: Any, ttl: int | None = None) -> None:
        """Set a value with optional TTL"""
        _validate_ttl(ttl)
        serialized = self._serialize_value(value)
        client = await self._get_client()
        result = await cast(
            "Awaitable[Any]", client.set(self._key(key), serialized, ex=ttl)
        )
        if result is not True:
            raise RuntimeError("Invalid Redis write acknowledgement; outcome unknown")

    def _serialize_value(self, value: Any) -> Any:
        """Serialize both regular and atomic writes using the same format."""
        from quadkit.domain import DomainModel

        if isinstance(value, DomainModel):
            value = value.model_dump()
        elif hasattr(value, "json"):
            return value.json()
        return dumps(value, default=self._json_encoder)

    async def set_if_absent(self, key: str, value: Any, ttl: int | None = None) -> bool:
        """Atomically insert a value with its expiry using Redis SET NX."""
        if ttl is not None and (type(ttl) is not int or ttl <= 0):
            raise ValueError("Atomic insert TTL must be a positive integer")
        client = await self._get_client()
        result = await cast(
            "Awaitable[Any]",
            client.set(self._key(key), self._serialize_value(value), ex=ttl, nx=True),
        )
        # redis-py SET NX parses OK as True and a nil response as None;
        # some conforming client adapters use False for the nil response.
        if result is True:
            return True
        if result is None or result is False:
            return False
        raise RuntimeError("Invalid Redis atomic insert outcome")

    async def compare_and_set(
        self, key: str, expected: str, value: Any, ttl: int | None = None
    ) -> bool:
        """Atomically replace a matching serialized string and apply its new TTL."""
        if not isinstance(expected, str):
            raise TypeError("Expected state value must be a string")
        if ttl is not None and (type(ttl) is not int or ttl <= 0):
            raise ValueError("Conditional replacement TTL must be a positive integer")
        expected_data = self._serialize_value(expected)
        replacement = self._serialize_value(value)
        client = await self._get_client()
        result = await cast(
            "Awaitable[Any]",
            client.eval(
                _COMPARE_AND_SET,
                1,
                self._key(key),
                expected_data,
                replacement,
                str(ttl) if ttl is not None else "",
            ),
        )
        return _conditional_result(result)

    async def compare_and_delete(self, key: str, expected: str) -> bool:
        """Atomically delete a matching serialized string."""
        if not isinstance(expected, str):
            raise TypeError("Expected state value must be a string")
        expected_data = self._serialize_value(expected)
        client = await self._get_client()
        result = await cast(
            "Awaitable[Any]",
            client.eval(_COMPARE_AND_DELETE, 1, self._key(key), expected_data),
        )
        return _conditional_result(result)

    async def delete(self, key: str) -> bool:
        """Delete a value by key"""
        client = await self._get_client()
        result = await cast("Awaitable[Any]", client.delete(self._key(key)))
        return _conditional_result(result)

    async def exists(self, key: str) -> bool:
        """Check whether a key exists."""
        client = await self._get_client()
        result = await client.exists(self._key(key))
        if type(result) is not int or result not in (0, 1):
            raise RuntimeError("Invalid Redis exists acknowledgement")
        return result == 1

    async def expire(self, key: str, ttl: int) -> bool:
        """Set expiration on a key; False when the key does not exist."""
        _validate_ttl(ttl)
        if ttl is None:
            raise ValueError("TTL must be a positive integer")
        client = await self._get_client()
        return _redis_boolean(
            await cast("Awaitable[Any]", client.expire(self._key(key), ttl))
        )

    async def ttl(self, key: str) -> int:
        """Remaining TTL in seconds; -1 with no expiry, -2 when absent."""
        client = await self._get_client()
        # Redis already returns -1 for "no expiry" and -2 for "no such key",
        # which is exactly the StateStoreProtocol contract.
        result = await client.ttl(self._key(key))
        if type(result) is not int or result < -2:
            raise RuntimeError("Invalid Redis TTL acknowledgement")
        return result

    async def get_many(self, keys: list[str]) -> dict[str, Any]:
        """Fetch several keys at once; absent keys are omitted."""
        return await self.get_bulk(keys)

    async def set_many(self, items: dict[str, Any], ttl: int | None = None) -> None:
        """Persist several key-value pairs in one call."""
        _validate_ttl(ttl)
        for key, value in items.items():
            await self.set(key, value, ttl)

    async def get_bulk(self, keys: list[str]) -> dict[str, Any]:
        """Get multiple values by keys"""
        if not keys:
            return {}
        client = await self._get_client()
        prefixed_keys = [self._key(k) for k in keys]
        values = await client.mget(prefixed_keys)
        if not isinstance(values, (list, tuple)) or len(values) != len(keys):
            raise RuntimeError("Invalid Redis bulk read response")

        result = {}
        for key, value in zip(keys, values, strict=False):
            if value is not None:
                result[key] = loads(value)
        return result

    async def keys(self, pattern: str) -> list[str]:
        """Enumerate matching logical keys, stripping this store's literal prefix.

        Redis SCAN is not a snapshot; duplicate keys are removed and malformed
        or out-of-prefix responses fail before a caller can act on them.
        """
        if not isinstance(pattern, str):
            raise TypeError("pattern must be a string")
        client = await self._get_client()
        found: set[str] = set()
        async for raw in client.scan_iter(
            match=escape_redis_glob(self.prefix) + pattern, count=500
        ):
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8")
            if not isinstance(raw, str) or not raw.startswith(self.prefix):
                raise RuntimeError("Invalid Redis scan response")
            found.add(raw[len(self.prefix) :])
        return sorted(found)

    async def health_check(self, timeout: float = 5.0) -> HealthCheckResult:
        """Check the health of the state store"""
        start_time = time.monotonic()
        try:
            client = await self._get_client()
            # Wrap ping in wait_for so internal coroutines are properly
            # cancelled on timeout rather than abandoned.
            pong = await asyncio.wait_for(
                cast("Awaitable[Any]", client.ping()), timeout=timeout
            )
            if pong is not True:
                raise RuntimeError("Invalid Redis ping response")
            # Get basic server stats when permitted; ACL-restricted Redis/Valkey
            # users (-@dangerous) and Redis proxies may reject INFO even when
            # PING and data commands are healthy.
            info: dict[str, Any] = {}
            try:
                info = await cast("Awaitable[dict[str, Any]]", client.info())
            except ResponseError:
                logger.debug(
                    "Redis INFO command unavailable during health check; continuing after PING"
                )
            duration_ms = (time.monotonic() - start_time) * 1000
            return HealthCheckResult(
                component="state_store",
                status=HealthStatus.HEALTHY,
                message="Redis state store is healthy",
                details={
                    "driver": "redis",
                    "connected_clients": info.get("connected_clients", 0),
                    "used_memory": info.get("used_memory_human", "unknown"),
                },
                duration_ms=duration_ms,
                checked_at=datetime.now(UTC),
            )
        except Exception as exc:  # noqa: BLE001 — a health-check failure degrades the status, never raises
            duration_ms = (time.monotonic() - start_time) * 1000
            logger.error("Redis health check failed", error_type=type(exc).__name__)
            return HealthCheckResult(
                component="state_store",
                status=HealthStatus.UNHEALTHY,
                message="Redis state store unhealthy",
                error=type(exc).__name__,
                details={
                    "driver": "redis",
                },
                duration_ms=duration_ms,
                checked_at=datetime.now(UTC),
            )
