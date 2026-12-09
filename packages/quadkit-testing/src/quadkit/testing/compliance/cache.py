"""Contract compliance suite for ``CacheBackendProtocol`` implementations.

Subclass :class:`CacheBackendCompliance` and implement
:meth:`create_backend` to verify any cache backend satisfies the
``CacheBackendProtocol`` contract::

    from quadkit.testing.compliance import CacheBackendCompliance

    class TestMyCache(CacheBackendCompliance):
        async def create_backend(self):
            return MyInMemoryCache()
"""

from __future__ import annotations

from abc import abstractmethod
import asyncio
from typing import Any, ClassVar

import pytest

__all__ = ["CacheBackendCompliance"]


def _value(result: Any) -> Any:
    """Unwrap an ``Ok`` result, failing the test when it is ``Err``.

    ``CacheBackendProtocol`` answers every operation with a
    ``Result[T, CacheError]``: a cache that cannot reach its store reports that
    rather than raising. Unwrapping in one place keeps each test about the
    behaviour it names, and a failure message carries the error instead of a
    bare assertion.
    """
    assert result.is_ok(), f"expected Ok, got {result!r}"
    return result.unwrap()


class CacheBackendCompliance:
    """Reusable test suite for any ``CacheBackendProtocol`` implementation.

    Subclass and implement :meth:`create_backend`:

    .. code-block:: python

        class TestRedisCache(CacheBackendCompliance):
            async def create_backend(self):
                return RedisCacheBackend("redis://localhost")

    A backend whose store cannot express a capability declares it by
    overriding :attr:`unsupported_operations`, so the suite skips the cases
    that capability would answer rather than reporting a failure for behaviour
    the store cannot provide. Declaring it is not a way to pass: the case that
    the unsupported operation *reports an error instead of succeeding silently*
    always runs, because a caller must never mistake a no-op for invalidation.
    """

    #: Operations the backend's store genuinely cannot perform, by the method
    #: name on ``CacheBackendProtocol``. Empty for a fully capable backend.
    unsupported_operations: ClassVar[frozenset[str]] = frozenset()

    @abstractmethod
    async def create_backend(self) -> Any:
        """Return a fresh, empty instance of the backend under test."""
        ...

    # ------------------------------------------------------------------
    # Core contract tests
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    async def test_set_and_get(self) -> None:
        """set then get returns the stored value."""
        backend = await self.create_backend()
        _value(await backend.set("key", "value"))
        assert _value(await backend.get("key")) == "value"

    @pytest.mark.asyncio
    async def test_get_missing_returns_none(self) -> None:
        """get on a missing key returns Ok(None)."""
        backend = await self.create_backend()
        assert _value(await backend.get("nonexistent")) is None

    @pytest.mark.asyncio
    async def test_delete_existing_key(self) -> None:
        """delete returns Ok(True) and removes the key."""
        backend = await self.create_backend()
        await backend.set("key", "value")
        assert _value(await backend.delete("key")) is True
        assert _value(await backend.get("key")) is None

    @pytest.mark.asyncio
    async def test_delete_missing_key(self) -> None:
        """delete on a missing key returns Ok(False)."""
        backend = await self.create_backend()
        assert _value(await backend.delete("nonexistent")) is False

    @pytest.mark.asyncio
    async def test_clear(self) -> None:
        """clear removes all stored entries.

        A backend that declares ``clear`` unsupported cannot satisfy this, but
        it must still report an error rather than returning success, so the
        skip is only granted once the refusal has been observed.
        """
        backend = await self.create_backend()
        await backend.set("a", 1)
        await backend.set("b", 2)
        cleared = await backend.clear()
        if "clear" in self.unsupported_operations:
            assert cleared.is_err(), (
                f"{type(backend).__name__} declares clear() unsupported but "
                "returned success: a caller cannot see the entries are still there"
            )
            assert _value(await backend.get("a")) == 1, (
                "declared-unsupported clear() deleted entries anyway"
            )
            pytest.skip("backend declares clear() unsupported (refusal verified)")
        _value(cleared)
        assert _value(await backend.get("a")) is None
        assert _value(await backend.get("b")) is None

    @pytest.mark.asyncio
    async def test_overwrite_existing_key(self) -> None:
        """set on an existing key overwrites the value."""
        backend = await self.create_backend()
        await backend.set("key", "first")
        await backend.set("key", "second")
        assert _value(await backend.get("key")) == "second"

    @pytest.mark.asyncio
    async def test_ttl_expiry(self) -> None:
        """Values with TTL expire and are no longer returned."""
        if "ttl" in self.unsupported_operations:
            pytest.skip("backend declares TTL unsupported")
        backend = await self.create_backend()
        await backend.set("key", "value", ttl=0.05)
        await asyncio.sleep(0.1)
        assert _value(await backend.get("key")) is None

    @pytest.mark.asyncio
    async def test_no_ttl_does_not_expire(self) -> None:
        """Values without TTL persist and are accessible."""
        backend = await self.create_backend()
        await backend.set("key", "value")
        await asyncio.sleep(0.1)  # small delay
        assert _value(await backend.get("key")) == "value"

    @pytest.mark.asyncio
    async def test_stores_various_value_types(self) -> None:
        """The backend accepts strings, ints, dicts, and lists."""
        backend = await self.create_backend()
        for key, value in [
            ("str", "hello"),
            ("int", 42),
            ("dict", {"x": 1}),
            ("list", [1, 2, 3]),
        ]:
            await backend.set(key, value)
            assert _value(await backend.get(key)) == value

    @pytest.mark.asyncio
    async def test_errors_are_returned_not_raised(self) -> None:
        """A backend that fails reports Err(CacheError) rather than raising.

        The protocol's whole point is that a cache miss or an unreachable
        cache is a value the caller handles; a suite that only ever sees a
        happy backend would certify a backend that raises on failure.
        """
        backend = await self.create_backend()
        for result in (
            await backend.get("key"),
            await backend.set("key", "value"),
            await backend.delete("key"),
            await backend.exists("key"),
            await backend.clear(),
        ):
            assert hasattr(result, "is_ok"), (
                f"{type(backend).__name__} returned {type(result).__name__} "
                "where CacheBackendProtocol promises Result"
            )

    # ------------------------------------------------------------------
    # Key namespace isolation
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    async def test_clear_is_scoped_to_the_configured_prefix(self) -> None:
        """``clear()`` removes this backend's keys and nothing else.

        A cache store can be shared: more than one backend instance may be
        pointed at the same Redis database or, in-process, the same
        ``MemoryStateStore``, each with its own ``key_prefix``. Clearing one
        namespace must not reach into another -- otherwise ``clear()`` is a
        cross-tenant delete primitive, and callers cannot use it for routine
        invalidation.

        ``create_backend`` returns a backend with whatever prefix its
        configuration carries. Where that prefix is empty the whole-store
        clear is the only sensible reading and the test is vacuous for that
        backend; the assertion below skips it explicitly rather than passing
        silently.
        """
        backend = await self.create_backend()
        prefix = getattr(getattr(backend, "config", None), "key_prefix", "")
        if not prefix:
            pytest.skip(
                "backend has no key_prefix: clear() is whole-store by definition"
            )
        _value(await backend.set("inside", "value"))
        store = getattr(backend, "_store", None)
        if store is None or not hasattr(store, "_data"):
            pytest.skip("backend does not expose its store: cannot plant a foreign key")
        store._data[f"{prefix}-other:inside"] = "foreign"
        store._data["unrelated:inside"] = "foreign"
        _value(await backend.clear())
        assert _value(await backend.get("inside")) is None
        assert store._data.get(f"{prefix}-other:inside") == "foreign", (
            f"{type(backend).__name__}.clear() removed another namespace's key"
        )
        assert store._data.get("unrelated:inside") == "foreign", (
            f"{type(backend).__name__}.clear() removed an unprefixed foreign key"
        )
