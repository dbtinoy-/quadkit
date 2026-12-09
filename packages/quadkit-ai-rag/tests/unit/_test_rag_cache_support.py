"""Shared fixtures/stubs for test_rag_cache tests.

``MockCacheBackend`` mirrors the platform ``CacheBackendProtocol``
contract: every operation returns a ``Result`` (``Ok``/``Err``) rather
than a bare value, and pattern invalidation is exposed as
``delete_pattern``.
"""

from __future__ import annotations

from typing import Any

from quadkit.result import Ok


class MockCacheBackend:
    def __init__(self):
        self._data = {}

    async def get(self, key: str) -> Any:
        return Ok(self._data.get(key))

    async def set(self, key: str, value: Any, ttl: int | None = None) -> Any:
        self._data[key] = value
        return Ok(None)

    async def delete(self, key: str) -> Any:
        if key in self._data:
            del self._data[key]
            return Ok(True)
        return Ok(False)

    async def delete_pattern(self, pattern: str) -> Any:
        count = 0
        keys_to_delete = []
        for k in self._data:
            if pattern in k:
                keys_to_delete.append(k)
        for k in keys_to_delete:
            del self._data[k]
            count += 1
        return Ok(count)

    async def clear(self) -> Any:
        self._data.clear()
        return Ok(None)
