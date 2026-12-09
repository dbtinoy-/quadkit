"""Live Redis checks for cache-memory key and observed identity boundaries."""

from dataclasses import replace
from datetime import UTC, datetime
import os
from uuid import uuid4

import pytest

from quadkit.ai.memory.backends.cache import CacheMemoryBackend
from quadkit.ai.memory.exceptions import MemoryStoreError
from quadkit.contracts.ai.memory import MemoryEntry, MemoryQuery

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("QUADKIT_TEST_REDIS_URL"), reason="live Redis required"
    ),
]


async def test_legacy_safe_keys_and_rejected_ambiguous_identities():
    from redis.asyncio import from_url

    from quadkit.cache.backends.redis.backend import RedisCacheBackend
    from quadkit.cache.config import CacheOperationConfig
    from quadkit.cache.stores.redis_state import RedisStateStore

    client = from_url(os.environ["QUADKIT_TEST_REDIS_URL"])
    prefix = "memory-boundary-" + uuid4().hex
    cache = RedisCacheBackend(
        RedisStateStore(client=client), CacheOperationConfig(key_prefix=prefix)
    )
    backend = CacheMemoryBackend(cache, ttl=60)
    entry = MemoryEntry(
        id="b",
        owner_id="a",
        content="example",
        role="user",
        timestamp=datetime.now(UTC),
    )
    try:
        # Pre-existing, unambiguous legacy keys remain readable by a cold instance.
        assert (await cache.set("mem:a:b", backend._to_json(entry), ttl=60)).is_ok()
        assert (await cache.set("mem:index:a", '["b"]')).is_ok()
        cold = CacheMemoryBackend(cache, ttl=60)
        assert [
            r.entry for r in await cold.retrieve(MemoryQuery(owner_id="a", query="x"))
        ] == [entry]
        await cold.store(replace(entry, content="updated"))
        assert (await backend.get_recent(1, "a"))[0].content == "updated"
        for bad in (
            replace(entry, id="b:c"),
            replace(entry, owner_id="a:b", id="c"),
            replace(entry, owner_id="index", id="a"),
        ):
            with pytest.raises(MemoryStoreError):
                await cold.store(bad)
        assert (await backend.get_recent(1, "a"))[0].content == "updated"
        assert await client.ttl(f"{prefix}:mem:a:b") > 0
        await cold.clear("a")
        assert await backend.get_recent(1, "a") == []
    finally:
        async for key in client.scan_iter(match=prefix + ":*"):
            await client.delete(key)
        await client.aclose()


async def test_existing_collided_index_fails_without_overwrite():
    from redis.asyncio import from_url

    from quadkit.cache.backends.redis.backend import RedisCacheBackend
    from quadkit.cache.config import CacheOperationConfig
    from quadkit.cache.stores.redis_state import RedisStateStore

    client = from_url(os.environ["QUADKIT_TEST_REDIS_URL"])
    prefix = "memory-index-collision-" + uuid4().hex
    cache = RedisCacheBackend(
        RedisStateStore(client=client), CacheOperationConfig(key_prefix=prefix)
    )
    backend = CacheMemoryBackend(cache)
    foreign = MemoryEntry(
        id="alice",
        owner_id="index",
        content="foreign",
        role="user",
        timestamp=datetime.now(UTC),
    )
    target = MemoryEntry(
        id="one",
        owner_id="alice",
        content="target",
        role="user",
        timestamp=datetime.now(UTC),
    )
    try:
        # This legacy entry and alice's index used exactly the same key.
        assert (await cache.set("mem:index:alice", backend._to_json(foreign))).is_ok()
        before = await client.get(f"{prefix}:mem:index:alice")
        with pytest.raises(MemoryStoreError):
            await backend.store(target)
        with pytest.raises(MemoryStoreError):
            await backend.clear("alice")
        assert await client.get(f"{prefix}:mem:index:alice") == before
        assert await client.get(f"{prefix}:mem:alice:one") is None
    finally:
        async for key in client.scan_iter(match=prefix + ":*"):
            await client.delete(key)
        await client.aclose()


@pytest.mark.parametrize("lost_key", ["mem:alice:one", "mem:index:alice"])
async def test_lost_set_reply_requires_explicit_reconciliation(lost_key):
    from redis.asyncio import from_url

    from quadkit.cache.backends.redis.backend import RedisCacheBackend
    from quadkit.cache.config import CacheOperationConfig
    from quadkit.cache.stores.redis_state import RedisStateStore
    from quadkit.result import Err

    client = from_url(os.environ["QUADKIT_TEST_REDIS_URL"])
    prefix = "memory-lost-reply-" + uuid4().hex
    cache = RedisCacheBackend(
        RedisStateStore(client=client), CacheOperationConfig(key_prefix=prefix)
    )

    class LostSetReply:
        async def get(self, key):
            return await cache.get(key)

        async def set(self, key, value, ttl=None):
            result = await cache.set(key, value, ttl=ttl)
            if key == lost_key:
                assert result.is_ok()
                return Err(RuntimeError("synthetic lost acknowledgement"))
            return result

        async def delete(self, key):
            return await cache.delete(key)

    entry = MemoryEntry(
        id="one",
        owner_id="alice",
        content="example",
        role="user",
        timestamp=datetime.now(UTC),
    )
    try:
        backend = CacheMemoryBackend(LostSetReply(), ttl=60)
        with pytest.raises(MemoryStoreError, match="Cache set failed"):
            await backend.store(entry)
        assert await client.exists(f"{prefix}:mem:alice:one") == 1
        assert bool(await client.exists(f"{prefix}:mem:index:alice")) == (
            lost_key == "mem:index:alice"
        )
        # This is an explicit retry after inspection, not automatic recovery.
        cold = CacheMemoryBackend(cache, ttl=60)
        await cold.store(entry)
        assert await cold.get_recent(1, "alice") == [entry]
    finally:
        async for key in client.scan_iter(match=prefix + ":*"):
            await client.delete(key)
        await client.aclose()


async def test_custom_cache_store_is_used_by_real_memory_module_across_restart():
    from redis.asyncio import from_url

    from quadkit import Application
    from quadkit.ai.memory import MemoryModule
    from quadkit.ai.memory.config import MemoryConfig
    from quadkit.ai.memory.retrieval.retriever import MemoryRetriever
    from quadkit.cache.backends.redis.backend import RedisCacheBackend
    from quadkit.cache.config import CacheOperationConfig
    from quadkit.cache.stores.redis_state import RedisStateStore
    from quadkit.contracts.ai.memory import EpisodicMemoryProtocol, MemoryStoreProtocol
    from quadkit.di.module import Module, module

    client = from_url(os.environ["QUADKIT_TEST_REDIS_URL"])
    prefix = "memory-module-" + uuid4().hex
    cache = RedisCacheBackend(
        RedisStateStore(client=client), CacheOperationConfig(key_prefix=prefix)
    )
    entry = MemoryEntry(
        id="one",
        owner_id="alice",
        content="persisted",
        role="user",
        timestamp=datetime.now(UTC),
    )
    first = CacheMemoryBackend(cache, ttl=60)
    second_client = from_url(os.environ["QUADKIT_TEST_REDIS_URL"])
    second_cache = RedisCacheBackend(
        RedisStateStore(client=second_client), CacheOperationConfig(key_prefix=prefix)
    )
    second = CacheMemoryBackend(second_cache, ttl=60)

    @module(
        imports=[
            MemoryModule.configure(
                MemoryConfig(default_backend="custom"),
                enable_consolidation=False,
                store=first,
            )
        ]
    )
    class FirstHost(Module):
        pass

    @module(
        imports=[
            MemoryModule.configure(
                MemoryConfig(default_backend="custom"),
                enable_consolidation=False,
                store=second,
            )
        ]
    )
    class SecondHost(Module):
        pass

    try:
        async with Application.boot(modules=[FirstHost]) as app:
            assert await app.container.resolve(MemoryStoreProtocol) is first
            episodic = await app.container.resolve(EpisodicMemoryProtocol)
            await episodic.record(entry)
        assert await client.get(f"{prefix}:mem:alice:one") is not None
        async with Application.boot(modules=[SecondHost]) as app:
            assert await app.container.resolve(MemoryStoreProtocol) is second
            retriever = await app.container.resolve(MemoryRetriever)
            result = await retriever.retrieve(
                MemoryQuery(owner_id="alice", query="persisted")
            )
            assert [hit.entry for hit in result] == [entry]
    finally:
        async for key in client.scan_iter(match=prefix + ":*"):
            await client.delete(key)
        await second_client.aclose()
        await client.aclose()
