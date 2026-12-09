"""In-process fake Redis client for docker-free tests."""

from __future__ import annotations

from collections.abc import AsyncIterator
import fnmatch
import time
from typing import Any

__all__ = ["FakeRedisClient"]


def _glob_match(pattern: str, key: str) -> bool:
    """Match a key against a Redis glob pattern.

    Redis patterns are glob-like: ``*``, ``?`` and ``[...]`` behave as they do
    in ``fnmatch``. ``fnmatch`` additionally treats ``[`` specially only when it
    closes, which matches Redis closely enough for the key patterns this
    codebase builds (a literal prefix plus ``*``).
    """
    return fnmatch.fnmatchcase(key, pattern)


class FakeRedisClient:
    """In-memory async client compatible with the ``redis.asyncio`` surface used by tests.

    Supports the subset of Redis commands exercised by quadkit-cache tests:
    ``ping``, ``set`` (with ``ex``/``px``/``nx``/``xx``), ``get``, ``delete``,
    ``exists``, ``expire``, ``ttl``, ``flushdb``, and ``close``.  All data is
    kept in process, so tests never touch the network or a pre-started
    Docker Compose stack.

    Example::

        client = FakeRedisClient()
        assert await client.ping() is True
        assert await client.set("key", "value", ex=60) is True
        assert await client.get("key") == "value"
    """

    def __init__(self) -> None:
        # Maps key → (value, expires_at or None) using time.monotonic().
        self._store: dict[str, tuple[Any, float | None]] = {}

    @staticmethod
    def _is_expired(expires_at: float | None) -> bool:
        """Return ``True`` when *expires_at* is in the past."""
        return expires_at is not None and time.monotonic() > expires_at

    def _get_entry(self, key: str) -> tuple[Any, float | None] | None:
        """Return the live entry for *key*, dropping expired ones."""
        entry = self._store.get(key)
        if entry is None:
            return None
        _value, expires_at = entry
        if self._is_expired(expires_at):
            del self._store[key]
            return None
        return entry

    async def ping(self) -> bool:
        """Return ``True`` — the in-process client is always reachable."""
        return True

    async def set(
        self,
        key: str,
        value: Any,
        ex: float | None = None,
        px: float | None = None,
        nx: bool = False,
        xx: bool = False,
        keepttl: bool = False,
    ) -> bool | None:
        """Store *value* under *key*, honouring expiry and set conditions.

        Mirrors ``redis.asyncio.Redis.set``: returns ``True`` when a value was
        written, ``None`` when ``nx``/``xx`` prevented the write.
        """
        existing = self._get_entry(key)
        if nx and existing is not None:
            return None
        if xx and existing is None:
            return None

        now = time.monotonic()
        if keepttl and existing is not None:
            expires_at = existing[1]
        elif ex is not None:
            expires_at = now + ex
        elif px is not None:
            expires_at = now + (px / 1000.0)
        else:
            expires_at = None

        self._store[key] = (value, expires_at)
        return True

    async def get(self, key: str) -> Any | None:
        """Return the stored value for *key*, or ``None`` when absent/expired."""
        entry = self._get_entry(key)
        if entry is None:
            return None
        return entry[0]

    async def delete(self, *keys: str) -> int:
        """Delete *keys*; return the number of keys actually removed."""
        removed = 0
        for key in keys:
            if self._store.pop(key, None) is not None:
                removed += 1
        return removed

    async def exists(self, *keys: str) -> int:
        """Return how many of *keys* currently hold live values."""
        return sum(1 for key in keys if self._get_entry(key) is not None)

    async def expire(self, key: str, seconds: float) -> bool:
        """Set a TTL of *seconds* on *key*; return ``True`` if the key exists."""
        entry = self._get_entry(key)
        if entry is None:
            return False
        value, _ = entry
        self._store[key] = (value, time.monotonic() + seconds)
        return True

    async def ttl(self, key: str) -> int:
        """Return seconds until *key* expires; ``-2`` when absent, ``-1`` when it never expires."""
        entry = self._get_entry(key)
        if entry is None:
            return -2
        expires_at = entry[1]
        if expires_at is None:
            return -1
        return max(0, int(expires_at - time.monotonic()))

    async def flushdb(self) -> bool:
        """Remove all entries from the fake store."""
        self._store.clear()
        return True

    def _live_keys(self) -> list[str]:
        """Return the keys currently holding live values, dropping expired ones."""
        return [key for key in list(self._store) if self._get_entry(key) is not None]

    async def keys(self, pattern: str = "*") -> list[str]:
        """Return the live keys matching the Redis glob *pattern*, sorted."""
        return sorted(key for key in self._live_keys() if _glob_match(pattern, key))

    async def scan_iter(
        self, match: str | None = None, count: int | None = None, **_: Any
    ) -> AsyncIterator[str]:
        """Yield the live keys matching *match*, like ``redis.asyncio`` does.

        ``count`` is accepted and ignored: it is a hint about how much work the
        real server does per round trip, not part of the result contract.

        Without this method the fake is not usable for anything that enumerates
        keys -- `RedisStateStore.keys`, and therefore ``RedisCacheBackend.clear``
        and ``delete_pattern``, raise ``AttributeError`` against it. Those are
        exactly the operations where a shared Redis database leaks across
        namespaces, so a fake that cannot answer them cannot be used to test
        the namespace boundary.
        """
        del count
        for key in self._live_keys():
            if match is None or _glob_match(match, key):
                yield key

    async def close(self) -> None:
        """No-op — the in-process client holds no connections."""
        return
