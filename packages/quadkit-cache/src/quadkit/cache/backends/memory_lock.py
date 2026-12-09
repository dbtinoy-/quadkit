"""In-memory lock store implementation"""

from __future__ import annotations

import sys
from typing import Any

from quadkit.contracts.core import HealthCheckResult, HealthStatus
from quadkit.contracts.core.stores import LockStoreProtocol
from quadkit.primitives import clock as ambient_clock


class MemoryLockStore(LockStoreProtocol):
    """In-memory lock store for testing"""

    def __init__(self) -> None:
        self._locks: dict[str, dict[str, Any]] = {}

    async def is_locked(self, key: str) -> bool:
        """Check if a key is locked"""
        if key in self._locks:
            lock_info = self._locks[key]
            if lock_info["expires_at"] > ambient_clock.monotonic():
                return True
            # Lock expired, remove it
            del self._locks[key]
        return False

    async def acquire(
        self,
        lock_name: str,
        owner: str,
        ttl: int,
    ) -> bool:
        """Attempt to acquire a lock.

        Args:
            lock_name: Name of the lock.
            owner: Lock owner identifier.
            ttl: Lock TTL in seconds.

        Returns:
            True if lock was acquired.
        """
        self._validate_owner_ttl(owner, ttl)
        now = ambient_clock.monotonic()
        self._cleanup_expired(lock_name, now)

        if lock_name in self._locks:
            # Lock already exists
            return False

        # Acquire the lock
        expires_at = now + ttl
        self._locks[lock_name] = {
            "expires_at": expires_at,
            "owner": owner,
        }
        return True

    async def release(self, lock_name: str, owner: str) -> bool:
        """Release a lock.

        Args:
            lock_name: Name of the lock.
            owner: Lock owner identifier.

        Returns:
            True if released successfully.
        """
        self._validate_owner(owner)
        now = ambient_clock.monotonic()
        self._cleanup_expired(lock_name, now)
        info = self._locks.get(lock_name)
        if not info:
            return False

        if info.get("owner") == owner:
            del self._locks[lock_name]
            return True

        # Cannot release someone else's lock
        return False

    async def extend(self, lock_name: str, owner: str, ttl: int) -> bool:
        """Renew an unexpired lock only when the owner matches."""
        self._validate_owner_ttl(owner, ttl)
        now = ambient_clock.monotonic()
        self._cleanup_expired(lock_name, now)
        info = self._locks.get(lock_name)
        if info is None or info["owner"] != owner:
            return False
        info["expires_at"] = now + ttl
        return True

    @staticmethod
    def _validate_owner(owner: str) -> None:
        if not isinstance(owner, str) or not owner:
            raise ValueError("owner must be a non-empty string")

    @classmethod
    def _validate_owner_ttl(cls, owner: str, ttl: int) -> None:
        cls._validate_owner(owner)
        if type(ttl) is not int or not 0 < ttl <= sys.maxsize:
            raise ValueError("ttl must be a positive integer")

    def _cleanup_expired(self, key: str, now: float) -> None:
        """Remove a lock whose expiry has passed."""
        info = self._locks.get(key)
        if info is not None and info["expires_at"] <= now:
            del self._locks[key]

    async def health_check(self, timeout: float = 5.0) -> HealthCheckResult:
        """Check the health of the lock store"""
        return HealthCheckResult(
            component="memory-lock",
            status=HealthStatus.HEALTHY,
            details={"driver": "memory", "locks_count": len(self._locks)},
        )
