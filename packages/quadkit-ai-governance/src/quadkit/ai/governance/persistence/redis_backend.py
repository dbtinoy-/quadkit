"""Redis-backed governance persistence backend.

Shared state backed by a :class:`~quadkit.contracts.infra.cache.CacheBackendProtocol`.
Read-modify-write operations are not atomic and do not enforce distributed quotas.
"""

from __future__ import annotations

from collections.abc import Awaitable
import math
import time
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from quadkit.ai.governance.exceptions import GovernancePersistenceError
from quadkit.ai.governance.persistence._convenience import GovernanceConvenience
from quadkit.ai.governance.persistence.safety import sanitize_persistence_errors
from quadkit.logging import safe_error_type
from quadkit.result import Result

if TYPE_CHECKING:
    from quadkit.contracts.infra.cache import CacheBackendProtocol

__all__ = ["RedisGovernancePersistence"]

_32_DAYS_SECONDS = 32 * 24 * 3600


async def _cache_payload(operation: Awaitable[object]) -> Any:
    """Await a cache operation and extract its payload without leaking details.

    Protocol-compliant backends return ``Result[Any | None, CacheError]``;
    plain values are treated as an ``Ok`` payload. Backend exceptions and
    ``Err`` results become type-only :class:`GovernancePersistenceError`
    instances so raw messages and cache keys cannot escape through errors.

    Args:
        operation: Awaitable returned by a cache ``get`` or ``set`` call.

    Returns:
        The payload — ``Any``, matching the cache protocol's payload type —
        or ``None`` for a successful miss.

    Raises:
        GovernancePersistenceError: When the backend reports or raises failure.
    """
    try:
        value = await operation
    except Exception as exc:  # noqa: BLE001 — backend exception messages may contain keys/URLs
        raise GovernancePersistenceError(
            f"Cache backend operation failed ({safe_error_type(exc)})"
        ) from None

    if isinstance(value, Result):
        if value.is_ok():
            return value.unwrap_or(None)
        error = value.unwrap_err()
        raise GovernancePersistenceError(
            f"Cache backend operation failed ({safe_error_type(error)})"
        ) from None
    return value


async def _cache_write(operation: Awaitable[object]) -> None:
    if await _cache_payload(operation) is not None:
        raise GovernancePersistenceError(
            "Invalid cache write acknowledgement; outcome unknown"
        )


def _number(value: Any) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("Expected a finite number")
    return float(value)


def _ttl(value: Any) -> int:
    if type(value) is not int or not 1 <= value <= 2**31 - 1:
        raise ValueError("Expected a positive TTL")
    return value


def _window(value: Any) -> float:
    number = _number(value)
    if not 0 < number < 2**31 - 1:
        raise ValueError("Expected a positive window")
    return number


def _stored_number(value: Any) -> float:
    if type(value) not in (str, bytes, int, float):
        raise ValueError("Invalid stored number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Invalid stored number")
    return number


def _stored_count(value: Any) -> int:
    if type(value) is int:
        count = value
    elif type(value) in (str, bytes):
        text = value.decode("ascii") if type(value) is bytes else value
        if not text.isascii() or not text.isdecimal():
            raise ValueError("Invalid request count")
        count = int(text)
    else:
        raise ValueError("Invalid request count")
    if count < 0:
        raise ValueError("Invalid request count")
    return count


class RedisGovernancePersistence(GovernanceConvenience):
    """Distributed governance persistence backed by a Quadkit CacheBackendProtocol.

    Request windows use a sorted-set approach:
    - Each request is stored as a member with its Unix timestamp as score.
    - Expired members (score < ``now - window``) are pruned on every read.

    Spend totals are stored as plain string floats with a configurable TTL.
    Native request commands and fallback/cache read-modify-write operations are
    not atomic. Do not use this backend alone for strict distributed quotas.

    Args:
        cache: A :class:`~quadkit.contracts.cache.CacheBackendProtocol` that has been
            connected and is ready to accept commands.  The backend is
            expected to be Redis-compatible.
    """

    _REQUEST_KEY_PREFIX = "ai:gov:req:"
    _SPEND_KEY_PREFIX = "ai:gov:spend:"
    _GAUGE_KEY_PREFIX = "ai:gov:gauge:"
    _CALENDAR_KEY_PREFIX = "ai:gov:cal:"

    def __init__(self, cache: CacheBackendProtocol) -> None:
        self._cache = cache

    @sanitize_persistence_errors
    async def incr_requests(self, key: str, window: float) -> int:
        """Use a sorted set to implement a sliding window counter.

        Uses an approximate, non-atomic counter if no raw sorted-set client is
        exposed. Once native operations start, failures do not trigger fallback:
        they propagate with an unknown outcome. Neither path is a strict
        concurrent quota mechanism.

        Args:
            key: Bucket key (e.g. ``"global"`` or a user/tenant id).
            window: Rolling window size in seconds.

        Returns:
            Number of requests (including the current one) inside the window.

        Raises:
            GovernancePersistenceError: When the cache backend fails or returns
                malformed stored state; messages contain only exception types.
        """
        window = _window(window)
        redis_key = f"{self._REQUEST_KEY_PREFIX}{key}"
        now = time.time()
        cutoff = now - window

        # Once native work starts, errors may follow mutations. Never fall back
        # to a separate counter after a partially applied operation.
        backend = self._cache
        raw = getattr(backend, "_client", None) or getattr(backend, "client", None)
        if raw is not None and hasattr(raw, "zremrangebyscore"):
            removed = await raw.zremrangebyscore(redis_key, "-inf", f"({cutoff}")
            if type(removed) is not int or removed < 0:
                raise ValueError("Invalid request prune acknowledgement")
            added = await raw.zadd(redis_key, {uuid4().hex: now})
            if type(added) is not int or added != 1:
                raise ValueError("Invalid request insert acknowledgement")
            expiry = await raw.expire(redis_key, int(window) + 1)
            if expiry is not True:
                raise ValueError("Invalid request expiry acknowledgement")
            count = await raw.zcard(redis_key)
            if type(count) is not int or count < 1:
                raise ValueError("Invalid request count")
            return count

        # Fallback: simple increment counter (less precise but always works)
        counter_key = f"{redis_key}:count"
        raw_val = await _cache_payload(self._cache.get(counter_key))
        current = _stored_count(raw_val) + 1 if raw_val is not None else 1
        await _cache_write(
            self._cache.set(counter_key, str(current), ttl=int(window) + 1)
        )
        return current

    @sanitize_persistence_errors
    async def read_requests(self, key: str, window: float) -> int:
        """Read the current request window without adding or pruning entries."""
        window = _window(window)
        redis_key = f"{self._REQUEST_KEY_PREFIX}{key}"
        raw = getattr(self._cache, "_client", None) or getattr(
            self._cache, "client", None
        )
        if raw is not None and hasattr(raw, "zremrangebyscore"):
            count = await raw.zcount(redis_key, time.time() - window, "+inf")
            if type(count) is not int or count < 0:
                raise ValueError("Invalid request count")
            return count
        value = await _cache_payload(self._cache.get(f"{redis_key}:count"))
        return _stored_count(value) if value is not None else 0

    @sanitize_persistence_errors
    async def add_spend(self, key: str, amount: float, ttl: int) -> float:
        """Add ``amount`` to the spend accumulator and return the new total.

        Infrastructure failures propagate (fail-closed by default at the
        manager); no value is invented on error.

        Args:
            key: Bucket key (e.g. ``"global:2025-06"``).
            amount: Cost amount to add.
            ttl: Time-to-live for the accumulator entry in seconds.

        Returns:
            Updated total spend.

        Raises:
            GovernancePersistenceError: When the cache backend fails or returns
                malformed stored state; messages contain only exception types.
        """
        amount = _number(amount)
        ttl = _ttl(ttl)
        redis_key = f"{self._SPEND_KEY_PREFIX}{key}"
        raw = await _cache_payload(self._cache.get(redis_key))
        current = _stored_number(raw) if raw is not None else 0.0
        updated = _number(current + amount)
        await _cache_write(self._cache.set(redis_key, str(updated), ttl=ttl))
        return updated

    @sanitize_persistence_errors
    async def get_spend(self, key: str) -> float:
        """Return the current accumulated spend for *key*.

        Args:
            key: Bucket key.

        Returns:
            Current spend; ``0.0`` if no data recorded.

        Raises:
            GovernancePersistenceError: When the cache backend fails or returns
                malformed stored state; messages contain only exception types.
        """
        redis_key = f"{self._SPEND_KEY_PREFIX}{key}"
        raw = await _cache_payload(self._cache.get(redis_key))
        return _stored_number(raw) if raw is not None else 0.0

    @sanitize_persistence_errors
    async def read_gauge(self, key: str) -> float:
        """Read the current gauge value for *key*.

        Args:
            key: Gauge key (e.g. ``"tenant:gpt4:remaining"``).

        Returns:
            Current gauge value; ``0.0`` if no data recorded.

        Raises:
            GovernancePersistenceError: When the cache backend fails or returns
                malformed stored state; messages contain only exception types.
        """
        redis_key = f"{self._GAUGE_KEY_PREFIX}{key}"
        raw = await _cache_payload(self._cache.get(redis_key))
        return _stored_number(raw) if raw is not None else 0.0

    @sanitize_persistence_errors
    async def write_gauge(self, key: str, value: float, ttl: int) -> None:
        _number(value)
        ttl = _ttl(ttl)
        redis_key = f"{self._GAUGE_KEY_PREFIX}{key}"
        await _cache_write(self._cache.set(redis_key, str(value), ttl=ttl))

    @sanitize_persistence_errors
    async def incr_gauge(self, key: str, delta: float, ttl: int) -> float:
        """Increment (or decrement) the gauge using non-atomic cache operations.

        Args:
            key: Gauge key.
            delta: Amount to add (can be negative).
            ttl: Time-to-live in seconds.

        Returns:
            The gauge value after applying *delta*.

        Raises:
            GovernancePersistenceError: When the cache backend fails or returns
                malformed stored state; messages contain only exception types.
        """
        delta = _number(delta)
        ttl = _ttl(ttl)
        redis_key = f"{self._GAUGE_KEY_PREFIX}{key}"
        raw = await _cache_payload(self._cache.get(redis_key))
        current = _stored_number(raw) if raw is not None else 0.0
        updated = max(_number(current + delta), 0.0)
        await _cache_write(self._cache.set(redis_key, str(updated), ttl=ttl))
        return updated

    @sanitize_persistence_errors
    async def add_calendar_entry(self, key: str, timestamp: float, ttl: int) -> None:
        timestamp = _number(timestamp)
        ttl = _ttl(ttl)
        redis_key = f"{self._CALENDAR_KEY_PREFIX}{key}"
        raw = await _cache_payload(self._cache.get(redis_key))
        entries: list[float] = []
        if raw is not None:
            entries = [_stored_number(v) for v in raw.split(",") if v]
        entries.append(timestamp)
        await _cache_write(
            self._cache.set(redis_key, ",".join(str(v) for v in entries), ttl=ttl)
        )

    @sanitize_persistence_errors
    async def query_calendar(self, key: str, start: float, end: float) -> list[float]:
        start, end = _number(start), _number(end)
        if start > end:
            raise ValueError("Invalid calendar range")
        redis_key = f"{self._CALENDAR_KEY_PREFIX}{key}"
        raw = await _cache_payload(self._cache.get(redis_key))
        if raw is None:
            return []
        entries = [_stored_number(v) for v in raw.split(",") if v]
        return sorted(v for v in entries if start <= v <= end)
