"""MongoDB retained projection against a real replica-set primary."""

import asyncio
from contextlib import asynccontextmanager
import os
from uuid import uuid4

import pytest

pytest.importorskip("motor.motor_asyncio")
from motor.motor_asyncio import AsyncIOMotorClient

from quadkit.events.exceptions import EventStoreError
from quadkit.events.messages.event import Event
from quadkit.events.stores.mongodb.atomic_state import MongoAtomicStringState
from quadkit.events.stores.mongodb.retained_feed import MongoRetainedFeed
from quadkit.events.stores.mongodb.retained_projection import MongoRetainedProjection

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("QUADKIT_TEST_MONGODB_URL"),
        reason="live MongoDB replica set required",
    ),
]


@asynccontextmanager
async def fixture():
    client = AsyncIOMotorClient(
        os.environ["QUADKIT_TEST_MONGODB_URL"], serverSelectionTimeoutMS=15000
    )
    db = client["quadkit_projection_" + uuid4().hex]
    try:
        await db.create_collection("feed")
        await db.create_collection("projection")
        feed_store = MongoAtomicStringState(db.feed)
        state = MongoAtomicStringState(db.projection)
        feed = MongoRetainedFeed(feed_store, "feed", uuid4())
        projection = MongoRetainedProjection(feed, state, "projection", uuid4())
        await feed.initialize()
        yield client, db, state, feed, projection
    finally:
        await client.drop_database(db.name)
        client.close()


def collect(state, event):
    return {"events": [*state["events"], event.event_type]}


async def test_competing_workers_cas_one_state_and_resume():
    async with fixture() as (_, _, state, feed, projection):
        await feed.append("a", [Event(event_type="A"), Event(event_type="B")], 0)
        await projection.initialize({"events": []})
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
        first = MongoRetainedProjection(
            feed, adapter, "projection", projection._projection_id
        )
        second = MongoRetainedProjection(
            feed, adapter, "projection", projection._projection_id
        )
        calls = []

        def reducer(data, event):
            calls.append(event.event_type)
            return collect(data, event)

        results = await asyncio.wait_for(
            asyncio.gather(first.advance(reducer), second.advance(reducer)), 10
        )
        assert sorted(item.snapshot.position for item in results) == [1, 2]
        assert calls.count("A") == 2
        assert calls.count("B") == 1
        resumed = MongoRetainedProjection(
            feed, state, "projection", projection._projection_id
        )
        snapshot = await resumed.snapshot()
        assert snapshot.position == 2
        assert snapshot.state == {"events": ["A", "B"]}
        assert (await resumed.advance(collect)).processed is False


async def test_lost_reply_and_cancelled_response_read_committed_state():
    async with fixture() as (_, _, state, feed, projection):
        await feed.append("a", [Event(event_type="A"), Event(event_type="B")])
        await projection.initialize({"events": []})

        class Lost:
            get = state.get
            set_if_absent = state.set_if_absent

            async def compare_and_set(self, *args):
                await state.compare_and_set(*args)
                raise OSError("private details")

        with pytest.raises(EventStoreError, match="outcome unknown") as exc:
            await MongoRetainedProjection(
                feed, Lost(), "projection", projection._projection_id
            ).advance(collect)
        assert "private" not in str(exc.value)
        assert (await projection.snapshot()).position == 1
        written = asyncio.Event()

        class Paused:
            get = state.get
            set_if_absent = state.set_if_absent

            async def compare_and_set(self, *args):
                result = await state.compare_and_set(*args)
                written.set()
                await asyncio.Event().wait()
                return result

        task = asyncio.create_task(
            MongoRetainedProjection(
                feed, Paused(), "projection", projection._projection_id
            ).advance(collect)
        )
        await asyncio.wait_for(written.wait(), 10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        snapshot = await projection.snapshot()
        assert snapshot.position == 2
        assert snapshot.state == {"events": ["A", "B"]}
        assert (await projection.advance(collect)).processed is False


async def test_projection_restore_can_replay_and_missing_feed_is_detected():
    async with fixture() as (_, db, _, feed, projection):
        await feed.append("a", [Event(event_type="A")])
        await projection.initialize({"events": []})
        old = await db.projection.find_one({"_id": projection._key})
        assert (await projection.advance(collect)).snapshot.position == 1
        await db.projection.replace_one({"_id": projection._key}, old)
        # A same-ID rollback can replay the reducer and cannot be detected.
        assert (await projection.advance(collect)).snapshot.position == 1
        await db.feed.delete_one({"_id": feed._key})
        with pytest.raises(EventStoreError, match="feed is missing"):
            await projection.snapshot()


async def test_concurrent_creation_and_wrong_identity():
    async with fixture() as (_, _, state, feed, projection):
        other = MongoRetainedProjection(feed, state, "projection", uuid4())
        results = await asyncio.gather(
            projection.initialize({"events": []}),
            other.initialize({"events": []}),
            return_exceptions=True,
        )
        assert sum(value is None for value in results) == 1
        assert sum(isinstance(value, EventStoreError) for value in results) == 1
        winner, loser = (
            (projection, other) if results[0] is None else (other, projection)
        )
        assert (await winner.snapshot()).position == 0
        with pytest.raises(EventStoreError, match="identity"):
            await loser.snapshot()
