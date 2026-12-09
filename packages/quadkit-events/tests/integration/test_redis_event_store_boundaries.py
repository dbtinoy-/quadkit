"""Real Redis round-trip and explicit demonstration of the non-atomic race."""

import asyncio
import os
from uuid import uuid4

import pytest

from quadkit.cache.stores.redis_state import RedisStateStore
from quadkit.events.exceptions import ConcurrencyError, EventStoreError
from quadkit.events.messages.event import Event
from quadkit.events.stores.redis import RedisEventStore

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("QUADKIT_TEST_REDIS_URL"), reason="live Redis required"
    ),
]


async def test_roundtrip_versions_compaction_and_subscriber_guard():
    import redis.asyncio as redis

    client = redis.from_url(os.environ["QUADKIT_TEST_REDIS_URL"])
    ns = "event-test-" + uuid4().hex
    store = RedisEventStore(RedisStateStore(client=client), ns)
    try:
        assert await store.append("a", [Event(event_type="Created")], 0) == 1
        assert await store.get_stream_version("a") == 1
        events = await store.read("a")
        assert len(events) == 1
        assert events[0].event_type == "Created"
        assert events[0].version == 1
        with pytest.raises(ConcurrencyError):
            await store.append("a", [Event()], 0)
        assert await store.compact("a", 1) == 1
        assert await store.read("a") == []
        assert await store.append("a", [Event(event_type="Second")], 1) == 2
        assert (await store.read("a"))[0].version == 2
        with pytest.raises(EventStoreError, match="cursor can skip"):
            await anext(store.subscribe())
    finally:
        await client.delete(f"{ns}:a:events", f"{ns}:a:version", f"{ns}:_streams")
        await client.aclose()


async def test_forced_concurrent_appends_can_lose_one_event():
    import redis.asyncio as redis

    client = redis.from_url(os.environ["QUADKIT_TEST_REDIS_URL"])
    ns = "event-race-" + uuid4().hex
    base = RedisStateStore(client=client)
    barrier = asyncio.Barrier(2)

    class SynchronizedReads:
        async def get(self, key):
            value = await base.get(key)
            if key.endswith(":events"):
                await barrier.wait()
            return value

        async def set(self, key, value, ttl=None):
            return await base.set(key, value, ttl)

    store = RedisEventStore(SynchronizedReads(), ns)
    try:
        outcomes = await asyncio.wait_for(
            asyncio.gather(
                store.append("a", [Event(event_type="One")], 0),
                store.append("a", [Event(event_type="Two")], 0),
            ),
            timeout=5,
        )
        assert outcomes == [1, 1]
        reader = RedisEventStore(base, ns)
        assert await reader.get_stream_version("a") == 1
        assert len(await reader.read("a")) == 1
    finally:
        await client.delete(f"{ns}:a:events", f"{ns}:a:version", f"{ns}:_streams")
        await client.aclose()


async def test_legacy_double_encoded_bytes_are_not_treated_as_empty():
    import redis.asyncio as redis

    client = redis.from_url(os.environ["QUADKIT_TEST_REDIS_URL"])
    ns = "event-legacy-" + uuid4().hex
    state = RedisStateStore(client=client)
    try:
        await state.set(f"{ns}:a:version", b"1")
        with pytest.raises(EventStoreError, match="version"):
            await RedisEventStore(state, ns).get_stream_version("a")
    finally:
        await client.delete(f"{ns}:a:version")
        await client.aclose()


async def test_failed_first_write_can_leave_orphaned_events():
    import redis.asyncio as redis

    client = redis.from_url(os.environ["QUADKIT_TEST_REDIS_URL"])
    ns = "event-lost-reply-" + uuid4().hex
    state = RedisStateStore(client=client)

    class LostReply:
        async def get(self, key):
            return await state.get(key)

        async def set(self, key, value, ttl=None):
            await state.set(key, value, ttl)
            return True

    try:
        with pytest.raises(EventStoreError, match="outcome unknown"):
            await RedisEventStore(LostReply(), ns).append("a", [Event()], 0)
        assert await state.get(f"{ns}:a:events") is not None
        assert await state.get(f"{ns}:a:version") is None
        assert await state.get(f"{ns}:_streams") is None
    finally:
        await client.delete(f"{ns}:a:events", f"{ns}:a:version", f"{ns}:_streams")
        await client.aclose()


async def test_orphaned_event_is_not_overwritten_on_retry():
    import redis.asyncio as redis

    client = redis.from_url(os.environ["QUADKIT_TEST_REDIS_URL"])
    ns = "event-orphan-" + uuid4().hex
    state = RedisStateStore(client=client)

    class LostReply:
        async def get(self, key):
            return await state.get(key)

        async def set(self, key, value, ttl=None):
            await state.set(key, value, ttl)
            return True

    try:
        with pytest.raises(EventStoreError, match="outcome unknown"):
            await RedisEventStore(LostReply(), ns).append(
                "a", [Event(event_type="original")], 0
            )
        raw = await state.get(f"{ns}:a:events")
        store = RedisEventStore(state, ns)
        for call in (
            store.read("a"),
            store.append("a", [Event(event_type="retry")], 0),
            store.compact("a", 1),
        ):
            with pytest.raises(EventStoreError, match="inconsistent"):
                await call
        assert await state.get(f"{ns}:a:events") == raw
        assert await state.get(f"{ns}:a:version") is None
    finally:
        await client.delete(f"{ns}:a:events", f"{ns}:a:version", f"{ns}:_streams")
        await client.aclose()


async def test_missing_history_rejected_but_fully_compacted_list_is_valid():
    import redis.asyncio as redis

    client = redis.from_url(os.environ["QUADKIT_TEST_REDIS_URL"])
    ns = "event-missing-" + uuid4().hex
    state = RedisStateStore(client=client)
    store = RedisEventStore(state, ns)
    try:
        assert await store.append("a", [Event()], 0) == 1
        await client.delete(f"{ns}:a:events")
        with pytest.raises(EventStoreError, match="inconsistent"):
            await store.read("a")
        with pytest.raises(EventStoreError, match="inconsistent"):
            await store.append("a", [Event()], 1)
        await state.set(f"{ns}:a:events", "[]")
        assert await store.read("a") == []
        assert await store.append("a", [Event()], 1) == 2
    finally:
        await client.delete(f"{ns}:a:events", f"{ns}:a:version", f"{ns}:_streams")
        await client.aclose()
