"""`MemcachedCacheBackend` against the shared cache compliance suite.

This is the backend that most needed it. It had no contract coverage at all,
and running the suite against it found three deviations from the protocol:

* ``get``/``set``/``delete``/``exists``/``clear`` returned bare values while
  ``CacheBackendProtocol`` promises ``Result[T, CacheError]``. The service layer
  carries ``hasattr(result, "is_ok")`` guards that exist only to cope with this;
  a caller that unwraps the protocol shape got ``AttributeError``.
* ``set`` serialized anything that was not a str or a number with
  ``str(value).encode()``, so a cached list came back as ``"[1, 2]"``. A cache
  that silently returns a different type than it stored cannot be detected by
  the caller.
* ``clear`` returned ``False`` for "not supported". A caller checking only for
  an error read that as a successful invalidation and served stale data.

No memcached server is required: ``pymemcache`` is only imported at module
level, and the backend accepts an injected client. The fake below implements
the four commands the backend actually issues, so the suite runs in CI without
a service.
"""

from __future__ import annotations

from typing import Any

import pytest

from quadkit.cache.backends.memcached.backend import MemcachedCacheBackend
from quadkit.cache.config.operation import CacheOperationConfig
from quadkit.testing.compliance import CacheBackendCompliance


class FakeMemcachedClient:
    """The subset of ``pymemcache`` the backend calls, in memory."""

    def __init__(self) -> None:
        self._data: dict[str, bytes] = {}

    async def get(self, key: str) -> Any | None:
        return self._data.get(key)

    async def set(self, key: str, value: Any, expire: int = 0) -> bool:
        del expire  # TTL is not exercised by the compliance suite's fakes
        self._data[key] = value
        return True

    async def delete(self, key: str) -> bool:
        return self._data.pop(key, None) is not None

    async def get_multi(self, keys: list[str]) -> dict[str, Any]:
        return {key: self._data[key] for key in keys if key in self._data}

    async def set_multi(self, items: dict[str, Any], expire: int = 0) -> list[str]:
        del expire
        self._data.update(items)
        return []


class TestMemcachedCacheCompliance(CacheBackendCompliance):
    """Verify MemcachedCacheBackend satisfies CacheBackendCompliance.

    ``clear`` and ``ttl`` are declared unsupported for the fake store used
    here: it keeps no key index (so nothing can be cleared by prefix) and does
    not run an expiry timer. Both are properties of memcached itself, not of
    this test harness -- `flush_all` is the only clear the protocol offers and
    it discards every application's data on the server.
    """

    unsupported_operations = frozenset({"clear", "ttl"})

    async def create_backend(self) -> object:
        """A backend over an injected fake client, with its own prefix."""
        backend = MemcachedCacheBackend(
            ["localhost:11211"],
            config=CacheOperationConfig(key_prefix="compliance"),
        )
        backend._client = FakeMemcachedClient()
        return backend


class TestMemcachedClearIsAnExplicitError:
    """`clear()` reports an error instead of pretending to have worked.

    Memcached cannot enumerate keys, so a namespace-scoped clear is impossible
    and ``flush_all`` would drop every application's entries on the server. The
    honest answer is an error. Returning ``False`` -- what the backend used to
    do -- is indistinguishable from success to a caller that checks ``is_err``.
    """

    async def test_clear_returns_err_not_false(self) -> None:
        """clear() is an explicit Err, so a no-op cannot be read as success."""
        backend = MemcachedCacheBackend(["localhost:11211"])
        backend._client = FakeMemcachedClient()
        result = await backend.clear()
        assert result.is_err(), "clear() reported success but cleared nothing"

    async def test_clear_error_names_the_reason(self) -> None:
        """The error says why, so a caller can act on it."""
        backend = MemcachedCacheBackend(["localhost:11211"])
        backend._client = FakeMemcachedClient()
        error = await backend.clear()
        message = str(error.unwrap_err()).lower()
        assert "memcached" in message
        assert "enumerat" in message or "not support" in message


class TestMemcachedRoundTripsValues:
    """A stored value reads back as the value stored, at any type.

    The backend used to ``str()`` every non-scalar, so a dict came back as its
    repr. These cases are the ones that were silently corrupted.
    """

    @pytest.mark.parametrize(
        "value",
        [
            [1, 2, 3],
            {"x": 1, "nested": {"y": [2]}},
            True,
            None,
            1.5,
            "plain string",
        ],
    )
    async def test_value_round_trips_unchanged(self, value: Any) -> None:
        """get() returns exactly what set() was given."""
        backend = MemcachedCacheBackend(["localhost:11211"])
        backend._client = FakeMemcachedClient()
        await backend.set("k", value)
        result = await backend.get("k")
        assert result.is_ok()
        assert result.unwrap() == value
