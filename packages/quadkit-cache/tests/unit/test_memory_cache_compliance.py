"""`MemoryCacheBackend` against the shared cache compliance suite.

No cache backend in this repository was actually compliance-tested. The Redis
suite existed but its `create_backend` skipped unconditionally -- a TODO left in
place -- so `CacheBackendCompliance` had zero real subclasses while its docstring
advertised it as "a reusable test suite for any `CacheBackendProtocol`
implementation".

The memory backend is the one every test, every development run and every
in-process deployment depends on, and it is the reference the Redis and
memcached backends are supposed to match. Running it against the same suite is
what makes the suite a *contract* rather than a template: a semantic difference
between backends now has somewhere to show up, and the next backend only has to
implement `create_backend` to inherit the same guarantees.

This file lives in `tests/unit` deliberately -- it needs no external service, so
there is no reason for it to be skipped in CI.
"""

from __future__ import annotations

import pytest

from quadkit.cache.backends.memory.backend import MemoryCacheBackend
from quadkit.cache.config.operation import CacheOperationConfig
from quadkit.testing.compliance import CacheBackendCompliance


class TestMemoryCacheBackendCompliance(CacheBackendCompliance):
    """Verify MemoryCacheBackend satisfies CacheBackendCompliance."""

    async def create_backend(self) -> object:
        """A fresh, empty backend per test, as the suite requires."""
        return MemoryCacheBackend()


class TestMemoryCacheBackendComplianceWithEviction(CacheBackendCompliance):  # noqa: E501 — name kept explicit
    """Same contract, with a bounded store.

    The suite's TTL and overwrite cases exercise entries that stay put; an
    implementation can satisfy all of them and still corrupt itself once LRU
    eviction starts running. A bounded backend is a different configuration of
    the same contract, not a different contract.
    """

    async def create_backend(self) -> object:
        return MemoryCacheBackend(max_size=4)


@pytest.mark.parametrize("max_size", [None, 4])
def test_scoped_max_size_matches_constructor(max_size: int | None) -> None:
    """Guard the fixture shape above: both configurations are real."""
    backend = MemoryCacheBackend(max_size=max_size)
    assert backend.max_size == max_size


class TestMemoryCacheBackendCompliancePrefixed(CacheBackendCompliance):
    """Same contract under a configured ``key_prefix``.

    A prefix changes what ``clear()`` means: it must remove this namespace and
    leave every other one intact. That is the case the previously-empty
    ``clear()`` got wrong, and it only shows up when a prefix is set.
    """

    async def create_backend(self) -> object:
        return MemoryCacheBackend(config=CacheOperationConfig(key_prefix="tenant-a"))
