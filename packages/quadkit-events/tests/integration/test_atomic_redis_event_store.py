"""Real Redis CAS integration; no failover or persistence guarantee is implied."""

import asyncio
import os
from uuid import uuid4

import pytest

from quadkit.cache.stores.redis_state import RedisStateStore
from quadkit.events.exceptions import ConcurrencyError, EventStoreError
from quadkit.events.messages.event import Event
from quadkit.events.stores.redis_atomic import AtomicRedisEventStore

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("QUADKIT_TEST_REDIS_URL"), reason="live Redis required"
    ),
]


@pytest.mark.parametrize("same_stream", [False, True])
async def test_real_redis_forced_first_insert_and_update_races(same_stream):
    import redis.asyncio as redis

    client = redis.from_url(os.environ["QUADKIT_TEST_REDIS_URL"])
    prefix, ns = "atomic-test-" + uuid4().hex + ":", "isolated"
    state = RedisStateStore(client=client, prefix=prefix)
    barrier = asyncio.Barrier(2)

    class Coordinated:
        hits = 0

        async def get(self, key):
            value = await state.get(key)
            if self.hits < 2:
                self.hits += 1
                await barrier.wait()
            return value

        async def set_if_absent(self, key, value, ttl=None):
            return await state.set_if_absent(key, value, ttl)

        async def compare_and_set(self, key, expected, value, ttl=None):
            return await state.compare_and_set(key, expected, value, ttl)

    try:
        store = AtomicRedisEventStore(Coordinated(), ns)
        for initial_version in (0, 1):
            outcomes = await asyncio.wait_for(
                asyncio.gather(
                    store.append("a", [Event(event_type="A")], initial_version),
                    store.append(
                        "a" if same_stream else "b",
                        [Event(event_type="B")],
                        initial_version,
                    ),
                    return_exceptions=True,
                ),
                timeout=5,
            )
            if same_stream:
                assert sum(value == initial_version + 1 for value in outcomes) == 1
                assert (
                    sum(isinstance(value, ConcurrencyError) for value in outcomes) == 1
                )
            else:
                assert outcomes == [initial_version + 1, initial_version + 1]
            # Reset coordination for the next update race.
            if not initial_version:
                store._store.hits = 0
                barrier = asyncio.Barrier(2)
        all_events = [event async for event in store.stream_all()]
        assert [event.sequence_number for event in all_events] == list(
            range(1, len(all_events) + 1)
        )
        assert len(all_events) == (2 if same_stream else 4)
        assert await client.ttl(prefix + ns + ":atomic-events-v1") == -1
        assert await store.compact("a", 1) == 1
        assert await store.get_stream_version("a") == 2
        with pytest.raises(EventStoreError, match="cursor can skip"):
            await anext(store.subscribe())
    finally:
        await client.delete(prefix + ns + ":atomic-events-v1")
        await client.aclose()


async def test_real_redis_lost_acknowledgement_has_ambiguous_outcome():
    import redis.asyncio as redis

    client = redis.from_url(os.environ["QUADKIT_TEST_REDIS_URL"])
    ns = "atomic-ack-" + uuid4().hex
    state = RedisStateStore(client=client)

    class LostReply:
        get = state.get
        compare_and_set = state.compare_and_set

        async def set_if_absent(self, key, value, ttl=None):
            await state.set_if_absent(key, value, ttl)
            raise OSError("private")

    try:
        store = AtomicRedisEventStore(LostReply(), ns)
        with pytest.raises(EventStoreError, match="outcome unknown"):
            await store.append("a", [Event(event_type="Written")], 0)
        assert (await store.read("a"))[0].event_type == "Written"
        with pytest.raises(ConcurrencyError):
            await store.append("a", [Event()], 0)
    finally:
        await client.delete(ns + ":atomic-events-v1")
        await client.aclose()
