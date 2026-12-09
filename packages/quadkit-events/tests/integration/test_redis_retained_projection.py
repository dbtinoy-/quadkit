"""Atomic state/checkpoint projection over a real standalone Redis."""

import asyncio
import os
from uuid import uuid4

import pytest

from quadkit.cache.stores.redis_state import RedisStateStore
from quadkit.events.exceptions import EventStoreError
from quadkit.events.messages.event import Event
from quadkit.events.stores.redis_projection import RedisRetainedProjection
from quadkit.events.stores.redis_retained import RedisRetainedFeed

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("QUADKIT_TEST_REDIS_URL"), reason="live Redis required"
    ),
]


def reduce_types(state, event):
    return {"types": [*state["types"], event.event_type]}


async def test_live_competing_processors_and_restart():
    import redis.asyncio as redis

    client = redis.from_url(os.environ["QUADKIT_TEST_REDIS_URL"])
    state = RedisStateStore(client=client, prefix="projection-test:")
    namespace, feed_id, projection_id = uuid4().hex, uuid4(), uuid4()
    feed = RedisRetainedFeed(state, namespace, feed_id)
    projection = RedisRetainedProjection(feed, state, namespace, projection_id)
    try:
        await feed.initialize()
        await feed.append("a", [Event(event_type="A"), Event(event_type="B")], 0)
        await projection.initialize({"types": []})
        barrier = asyncio.Barrier(2)

        class Coordinated:
            hits = 0

            async def get(self, key):
                value = await state.get(key)
                if self.hits < 2:
                    self.hits += 1
                    await barrier.wait()
                return value

            set_if_absent = state.set_if_absent
            compare_and_set = state.compare_and_set

        adapter = Coordinated()
        a = RedisRetainedProjection(feed, adapter, namespace, projection_id)
        b = RedisRetainedProjection(feed, adapter, namespace, projection_id)
        calls = []

        def reducer(current, event):
            calls.append(event.event_type)
            return reduce_types(current, event)

        results = await asyncio.wait_for(
            asyncio.gather(a.advance(reducer), b.advance(reducer)), 5
        )
        assert sorted(item.snapshot.position for item in results) == [1, 2]
        assert calls.count("A") == 2
        assert calls.count("B") == 1
        resumed = RedisRetainedProjection(feed, state, namespace, projection_id)
        saved = await resumed.snapshot()
        assert saved.position == 2
        assert saved.state == {"types": ["A", "B"]}
        assert (await resumed.advance(reduce_types)).processed is False
        assert await client.ttl("projection-test:" + resumed._key) == -1
        assert await client.ttl("projection-test:" + feed._key) == -1
    finally:
        await client.delete(
            "projection-test:" + projection._key, "projection-test:" + feed._key
        )
        await client.aclose()


async def test_live_lost_cas_response_and_restart():
    import redis.asyncio as redis

    client = redis.from_url(os.environ["QUADKIT_TEST_REDIS_URL"])
    state = RedisStateStore(client=client)
    namespace, feed_id, projection_id = uuid4().hex, uuid4(), uuid4()
    feed = RedisRetainedFeed(state, namespace, feed_id)
    normal = RedisRetainedProjection(feed, state, namespace, projection_id)

    class LostReply:
        get = state.get
        set_if_absent = state.set_if_absent

        async def compare_and_set(self, *args):
            await state.compare_and_set(*args)
            raise OSError("private")

    try:
        await feed.initialize()
        await feed.append("a", [Event(event_type="A")])
        await normal.initialize({"types": []})
        with pytest.raises(EventStoreError, match="outcome unknown") as exc:
            await RedisRetainedProjection(
                feed, LostReply(), namespace, projection_id
            ).advance(reduce_types)
        assert "private" not in str(exc.value)
        assert (await normal.snapshot()).state == {"types": ["A"]}
        assert (await normal.snapshot()).position == 1
        assert (await normal.advance(reduce_types)).processed is False
    finally:
        await client.delete(normal._key, feed._key)
        await client.aclose()
