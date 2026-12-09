"""In-memory state store implementation"""

from __future__ import annotations

from collections import OrderedDict
from datetime import datetime
from typing import Any
from uuid import UUID

from quadkit.contracts import HealthCheckResult, HealthStatus, StateStoreProtocol
from quadkit.primitives import clock as ambient_clock
from quadkit.serialization import dumps, loads


def _validate_ttl(ttl: int | None) -> None:
    if ttl is not None and (type(ttl) is not int or not 0 < ttl <= 2_147_483_647):
        raise ValueError("ttl must be None or a positive integer up to 2147483647")


class MemoryStateStore(StateStoreProtocol):
    """In-memory state store with optional LRU eviction.

    When *max_size* is provided the store enforces a capacity limit using a
    Least-Recently-Used (LRU) eviction policy: the entry that was least
    recently read **or** written is removed when the store is at capacity.
    When *max_size* is ``None`` the store grows without bound (suitable for
    tests and development; not recommended for production).
    """

    def __init__(self, max_size: int | None = None) -> None:
        """Initialise the state store.

        Args:
            max_size: Maximum number of entries to hold at once.  When the
                store is full and a new key is written the least-recently-used
                entry is evicted first.  ``None`` (default) disables eviction.
        """
        if max_size is not None and (type(max_size) is not int or max_size < 1):
            raise ValueError("max_size must be a positive integer or None")
        self.max_size = max_size
        #: Entries dropped to make room for new ones. Expired entries that
        #: happen to be reaped during a write are not evictions — they were
        #: going to disappear anyway — so only the LRU drop is counted here.
        self.eviction_count = 0
        # OrderedDict preserves insertion/access order for LRU tracking.
        self._data: OrderedDict[str, dict[str, Any]] = OrderedDict()

    def _serialize_value(self, value: Any) -> bytes:
        """Serialize value to JSON bytes with enhanced type support."""

        def encoder(obj: Any) -> Any:
            if isinstance(obj, datetime):
                return obj.isoformat()
            if isinstance(obj, UUID):
                return str(obj)
            if hasattr(obj, "__dict__"):
                return obj.__dict__
            return str(obj)

        return dumps(value, default=encoder)

    def _deserialize_value(self, value: bytes) -> Any:
        """Deserialize value from JSON bytes."""
        return loads(value)

    def _evict_expired(self) -> None:
        """Remove all expired entries in-place (single pass, no allocation)."""
        now = ambient_clock.timestamp()
        expired = [
            k
            for k, v in self._data.items()
            if v.get("expires_at") is not None and now >= v["expires_at"]
        ]
        for k in expired:
            del self._data[k]

    async def get(self, key: str) -> Any | None:
        """Get a value by key, touching it as most-recently-used."""
        if key not in self._data:
            return None

        entry = self._data[key]
        now = ambient_clock.timestamp()
        if entry.get("expires_at") is not None and now >= entry["expires_at"]:
            del self._data[key]
            return None

        # Move to end to mark as most-recently used
        if self.max_size is not None:
            self._data.move_to_end(key)

        return self._deserialize_value(entry["value"])

    async def set(self, key: str, value: Any, ttl: int | None = None) -> None:
        """Set a value with optional TTL, evicting the LRU entry if at capacity."""
        _validate_ttl(ttl)
        now = ambient_clock.timestamp()
        expires_at = now + ttl if ttl is not None else None
        serialized_value = self._serialize_value(value)

        if key in self._data:
            # Update existing entry and move to end (most recently used)
            self._data[key] = {"value": serialized_value, "expires_at": expires_at}
            if self.max_size is not None:
                self._data.move_to_end(key)
        else:
            # New entry — evict if at capacity
            if self.max_size is not None and len(self._data) >= self.max_size:
                # Try expired entries first; if none, evict the LRU (front)
                self._evict_expired()
                if len(self._data) >= self.max_size:
                    self._data.popitem(last=False)  # remove least-recently used
                    self.eviction_count += 1

            self._data[key] = {"value": serialized_value, "expires_at": expires_at}

    async def delete(self, key: str) -> bool:
        """Delete a value by key."""
        entry = self._data.pop(key, None)
        if entry is None:
            return False
        expires_at = entry.get("expires_at")
        return expires_at is None or ambient_clock.timestamp() < expires_at

    async def exists(self, key: str) -> bool:
        """Check if a key exists and has not expired."""
        if key not in self._data:
            return False
        entry = self._data[key]
        now = ambient_clock.timestamp()
        if entry.get("expires_at") is not None and now >= entry["expires_at"]:
            del self._data[key]
            return False
        return True

    async def expire(self, key: str, ttl: int) -> bool:
        """Set a new expiration on an existing, non-expired key."""
        _validate_ttl(ttl)
        if ttl is None:
            raise ValueError("ttl must be a positive integer")
        entry = self._data.get(key)
        if entry is None:
            return False
        now = ambient_clock.timestamp()
        expires_at = entry.get("expires_at")
        if expires_at is not None and now >= expires_at:
            del self._data[key]
            return False
        entry["expires_at"] = now + ttl
        if self.max_size is not None:
            self._data.move_to_end(key)
        return True

    async def ttl(self, key: str) -> int:
        """Remaining TTL in seconds; -1 with no expiry, -2 when absent."""
        entry = self._data.get(key)
        if entry is None:
            return -2
        now = ambient_clock.timestamp()
        expires_at = entry.get("expires_at")
        if expires_at is None:
            return -1
        if now >= expires_at:
            del self._data[key]
            return -2
        return max(0, int(expires_at - now))

    async def get_many(self, keys: list[str]) -> dict[str, Any]:
        """Fetch several keys at once; absent keys are omitted."""
        return await self.get_bulk(keys)

    async def set_many(self, items: dict[str, Any], ttl: int | None = None) -> None:
        """Persist several key-value pairs in one call."""
        _validate_ttl(ttl)
        for key, value in items.items():
            await self.set(key, value, ttl)

    async def clear(self) -> None:
        """Clear all values from the store."""
        self._data.clear()

    async def get_bulk(self, keys: list[str]) -> dict[str, Any]:
        """Get multiple values by keys."""
        result = {}
        for key in keys:
            value = await self.get(key)
            if value is not None or await self.exists(key):
                result[key] = value
        return result

    def get_stats(self) -> dict[str, Any]:
        """Return occupancy and eviction counts for administrative reporting.

        Reporting lives here rather than in each backend so a backend without
        an eviction counter of its own (the memory cache) still reports the
        evictions its store performed.
        """
        return {
            "entries": len(self._data),
            "max_size": self.max_size,
            "evictions": self.eviction_count,
        }

    async def health_check(self, timeout: float = 5.0) -> HealthCheckResult:
        """Check the health of the state store."""
        return HealthCheckResult(
            component="memory-state",
            status=HealthStatus.HEALTHY,
            details={
                "driver": "memory",
                "keys_count": len(self._data),
                "max_size": self.max_size,
                "evictions": self.eviction_count,
            },
        )
