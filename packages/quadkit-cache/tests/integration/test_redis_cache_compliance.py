"""Redis CacheBackend compliance test.

The previous version of this file skipped unconditionally:

    pytest.skip("TODO: wrap redis_client in StateStoreProtocol adapter before
                instantiating RedisCacheBackend")

so it certified nothing, and `CacheBackendCompliance` had no working subclass
anywhere in the repository. A test that always skips is worse than no test: it
shows as "covered" in a suite listing while never once comparing the Redis
backend to the contract its protocol promises.

`RedisCacheBackend` takes a `StateStoreProtocol`; `RedisStateStore` is that
store, so the adapter the TODO was waiting for is simply to construct one. The
`redis_client` fixture yields a real `redis.asyncio.Redis` client when a server
is reachable and an in-process `FakeRedisClient` otherwise, so this suite runs
in both environments and is not conditioned on Docker.

The marker is `requires_redis_backend` rather than `requires_redis`: the latter
tells pytest to skip the whole module when no server answers, which is exactly
the behaviour that turned this file into a no-op. What is required here is the
*backend*, not a live server.
"""

from __future__ import annotations

import itertools

import pytest

from quadkit.cache.backends.redis.backend import RedisCacheBackend
from quadkit.cache.config.operation import CacheOperationConfig
from quadkit.cache.stores.redis_state import RedisStateStore
from quadkit.testing.compliance import CacheBackendCompliance

pytestmark = [pytest.mark.integration]

# A counter, not `id(self)`: CPython reuses object addresses once a test
# instance is collected, so two tests could land on the same prefix and one
# could then see the other's keys. That is exactly the leak the namespace
# case in the suite is meant to catch, and a colliding prefix would hide it.
_PREFIX_SEQUENCE = itertools.count()


class TestRedisCacheCompliance(CacheBackendCompliance):
    """Verify RedisCacheBackend satisfies CacheBackendCompliance."""

    @pytest.fixture(autouse=True)
    def _setup(self, redis_client: object) -> None:
        """Capture the live (or fake) redis client for `create_backend`."""
        self._redis_client = redis_client

    async def create_backend(self) -> object:
        """A fresh backend on its own prefix, so tests cannot collide."""
        store = RedisStateStore(client=self._redis_client)
        config = CacheOperationConfig(key_prefix=f"compliance:{next(_PREFIX_SEQUENCE)}")
        return RedisCacheBackend(store=store, config=config)


class TestRedisEmptyPrefixIsRefused:
    """`clear()` and `delete_pattern()` refuse to run without a prefix.

    Every other backend call is scoped by key, so an empty prefix only makes
    keys collide. Bulk operations are different: they enumerate and delete, and
    an empty prefix means "every key in the database". On a Redis instance an
    application does not own -- a shared cache, a managed instance, a local
    server used by several apps -- that is a cross-application delete.

    `RedisCacheBackend` already refuses. Nothing pinned it, so relaxing the
    guard would have been a green test run. These cases are the reason the
    guard can be relied on.
    """

    @pytest.fixture(autouse=True)
    def _setup(self, redis_client: object) -> None:
        """Capture the live (or fake) redis client for `_backend`."""
        self._redis_client = redis_client

    async def _backend(self) -> RedisCacheBackend:
        store = RedisStateStore(client=self._redis_client)
        return RedisCacheBackend(
            store=store, config=CacheOperationConfig(key_prefix="")
        )

    async def test_clear_without_prefix_is_refused(self) -> None:
        """clear() reports Err rather than deleting the whole database."""
        backend = await self._backend()
        result = await backend.clear()
        assert result.is_err(), "clear() ran with no key prefix configured"

    async def test_delete_pattern_without_prefix_is_refused(self) -> None:
        """delete_pattern() reports Err rather than globbing the whole database."""
        backend = await self._backend()
        result = await backend.delete_pattern("*")
        assert result.is_err(), "delete_pattern() ran with no key prefix configured"

    async def test_refusal_leaves_other_applications_keys_alone(self) -> None:
        """A refused clear() does not touch keys outside any prefix."""
        backend = await self._backend()
        store = backend._store
        await store.set("someone-elses:key", "value")
        await backend.clear()
        assert await store.get("someone-elses:key") == "value"
