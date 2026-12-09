"""Retained atomic snapshot paging on standalone Redis, not failover."""

import asyncio
import os
from uuid import uuid4

import pytest

from quadkit.cache.stores.redis_state import RedisStateStore
from quadkit.events.exceptions import EventStoreError
from quadkit.events.messages.event import Event
from quadkit.events.stores.redis_retained import RedisRetainedFeed

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("QUADKIT_TEST_REDIS_URL"), reason="live Redis required"
    ),
]


async def test_real_redis_concurrent_appends_and_restart_with_exclusive_pages():
    import redis.asyncio as redis

    client = redis.from_url(os.environ["QUADKIT_TEST_REDIS_URL"])
    state = RedisStateStore(client=client, prefix="retained-")
    namespace, feed_id = uuid4().hex, uuid4()
    feed = RedisRetainedFeed(state, namespace, feed_id)
    try:
        await feed.initialize()
        barrier = asyncio.Barrier(2)

        class Coordinated:
            hits = 0

            async def get(self, key):
                raw = await state.get(key)
                if self.hits < 2:
                    self.hits += 1
                    await barrier.wait()
                return raw

            set_if_absent = state.set_if_absent
            compare_and_set = state.compare_and_set

        racing = RedisRetainedFeed(Coordinated(), namespace, feed_id)
        assert await asyncio.wait_for(
            asyncio.gather(
                racing.append("a", [Event(event_type="A")], 0),
                racing.append("b", [Event(event_type="B")], 0),
            ),
            5,
        ) == [1, 1]
        page = await feed.read_page(0, 1)
        assert page.highwater == 2
        assert [e.sequence_number for e in page.events] == [1]
        await feed.append("c", [Event(event_type="C")], 0)
        resumed = RedisRetainedFeed(state, namespace, feed_id)
        page = await resumed.read_page(1, 10)
        assert page.highwater == 3
        assert [e.sequence_number for e in page.events] == [2, 3]
        assert await client.ttl("retained-" + feed._key) == -1
        with pytest.raises(EventStoreError, match="cursor can skip"):
            await anext(resumed.subscribe())
        with pytest.raises(EventStoreError, match="compaction"):
            await resumed.compact("a", 1)
        with pytest.raises(EventStoreError, match="identity"):
            await RedisRetainedFeed(state, namespace, uuid4()).read_page()
        await client.delete("retained-" + feed._key)
        with pytest.raises(EventStoreError, match="missing"):
            await resumed.append("d", [Event()], 0)
    finally:
        await client.delete("retained-" + feed._key)
        await client.aclose()


async def test_real_redis_lost_write_reply_is_reconciled_from_snapshot():
    import redis.asyncio as redis

    client = redis.from_url(os.environ["QUADKIT_TEST_REDIS_URL"])
    state = RedisStateStore(client=client)
    namespace, feed_id = "retained-" + uuid4().hex, uuid4()
    feed = RedisRetainedFeed(state, namespace, feed_id)

    class LostReply:
        get = state.get
        set_if_absent = state.set_if_absent

        async def compare_and_set(self, *args):
            await state.compare_and_set(*args)
            raise OSError("private response")

    try:
        await feed.initialize()
        with pytest.raises(EventStoreError, match="outcome unknown") as exc:
            await RedisRetainedFeed(LostReply(), namespace, feed_id).append(
                "a", [Event(event_type="written")], 0
            )
        assert "private" not in str(exc.value)
        page = await feed.read_page()
        assert page.highwater == 1
        assert page.events[0].event_type == "written"
    finally:
        await client.delete(feed._key)
        await client.aclose()
