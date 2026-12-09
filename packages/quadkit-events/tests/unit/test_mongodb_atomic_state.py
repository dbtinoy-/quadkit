"""MongoDB atomic string adapter acknowledgement and request contracts."""

from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

pytest.importorskip("pymongo")
from pymongo import ReadPreference
from pymongo.errors import DuplicateKeyError
from pymongo.results import InsertOneResult, UpdateResult

from quadkit.events.exceptions import EventStoreError
from quadkit.events.stores.mongodb.atomic_state import MongoAtomicStringState
from quadkit.events.stores.mongodb.retained_feed import MongoRetainedFeed

pytestmark = pytest.mark.asyncio


def setup():
    collection = MagicMock()
    collection.with_options.return_value = collection
    collection.find_one = AsyncMock(return_value=None)
    collection.insert_one = AsyncMock(return_value=InsertOneResult("key", True))
    collection.replace_one = AsyncMock(
        return_value=UpdateResult(
            {"n": 1, "nModified": 1, "ok": 1, "updatedExisting": True}, True
        )
    )
    state = MongoAtomicStringState(collection, timeout_ms=4321)
    return collection, state


async def test_configures_concerns_and_exact_binary_collation():
    collection, state = setup()
    opts = collection.with_options.call_args.kwargs
    assert opts["read_preference"] == ReadPreference.PRIMARY
    assert opts["read_concern"].level == "linearizable"
    assert opts["write_concern"].document == {
        "wtimeout": 4321,
        "j": True,
        "w": "majority",
    }
    assert await state.get("key") is None
    assert collection.find_one.await_args.kwargs == {
        "max_time_ms": 4321,
        "collation": {"locale": "simple"},
    }
    assert await state.set_if_absent("key", "old") is True
    assert await state.compare_and_set("key", "old", "new") is True
    collection.replace_one.assert_awaited_once_with(
        {"_id": "key", "value": "old"},
        {"_id": "key", "value": "new"},
        upsert=False,
        collation={"locale": "simple"},
    )


@pytest.mark.parametrize(
    "doc",
    [
        {"_id": "wrong", "value": "x"},
        {"_id": "key", "value": 7},
        {"_id": "key", "value": "x", "other": 1},
        "private",
    ],
)
async def test_corrupt_read_is_rejected_and_redacted(doc):
    collection, state = setup()
    collection.find_one.return_value = doc
    with pytest.raises(EventStoreError, match="read failed") as exc:
        await state.get("key")
    assert "private" not in str(exc.value)


@pytest.mark.parametrize(
    "ack",
    [None, object(), InsertOneResult("wrong", True), InsertOneResult("key", False)],
)
async def test_bad_insert_ack_is_unknown(ack):
    collection, state = setup()
    collection.insert_one.return_value = ack
    with pytest.raises(EventStoreError, match="acknowledgement; outcome unknown"):
        await state.set_if_absent("key", "value")


@pytest.mark.parametrize(
    "raw",
    [
        {"n": 2, "nModified": 1, "ok": 1},
        {"n": 0, "nModified": 1, "ok": 1},
        {"n": 1, "nModified": 0, "ok": 1},
        {"n": 1, "nModified": 1, "upserted": "key", "ok": 1},
    ],
)
async def test_bad_cas_ack_is_unknown(raw):
    collection, state = setup()
    collection.replace_one.return_value = UpdateResult(raw, True)
    with pytest.raises(EventStoreError, match="CAS failed; outcome unknown"):
        await state.compare_and_set("key", "old", "new")


async def test_same_value_noop_cas_and_unmatched_cas():
    collection, state = setup()
    collection.replace_one.return_value = UpdateResult(
        {"n": 1, "nModified": 0, "ok": 1}, True
    )
    assert await state.compare_and_set("key", "same", "same") is True
    collection.replace_one.return_value = UpdateResult(
        {"n": 0, "nModified": 0, "ok": 1}, True
    )
    assert await state.compare_and_set("key", "old", "new") is False


@pytest.mark.parametrize(
    "details",
    [
        None,
        {"code": 11000, "keyPattern": {"other": 1}, "keyValue": {"other": "secret"}},
        {"code": 11000, "keyPattern": {"_id": 1}, "keyValue": {"_id": "other"}},
    ],
)
async def test_unproven_duplicate_is_unknown(details):
    collection, state = setup()
    collection.insert_one.side_effect = DuplicateKeyError("private", 11000, details)
    with pytest.raises(EventStoreError, match="outcome unknown") as exc:
        await state.set_if_absent("key", "value")
    assert "private" not in str(exc.value)
    collection.find_one.assert_not_awaited()


async def test_duplicate_id_is_confirmed_with_linearizable_read():
    collection, state = setup()
    details = {"code": 11000, "keyPattern": {"_id": 1}, "keyValue": {"_id": "key"}}
    collection.insert_one.side_effect = DuplicateKeyError("private", 11000, details)
    with pytest.raises(EventStoreError, match="conflict is ambiguous"):
        await state.set_if_absent("key", "value")
    collection.find_one.return_value = {"_id": "key", "value": "old"}
    assert await state.set_if_absent("key", "value") is False


async def test_input_validation_before_io():
    collection, state = setup()
    for key in ("", 4, "x" * 513, "\ud800"):
        with pytest.raises(ValueError, match="key"):
            await state.get(key)
    with pytest.raises(ValueError, match="TTL"):
        await state.set_if_absent("key", "value", 1)
    with pytest.raises(ValueError, match="expected"):
        await state.compare_and_set("key", None, "value")
    with pytest.raises(ValueError, match="timeout_ms"):
        MongoAtomicStringState(collection, timeout_ms=True)
    with pytest.raises(ValueError, match="max_state_bytes"):
        MongoRetainedFeed(
            state, "namespace", uuid4(), max_state_bytes=15 * 1024 * 1024 + 1
        )
    collection.find_one.assert_not_awaited()
    collection.insert_one.assert_not_awaited()
    collection.replace_one.assert_not_awaited()


async def test_mongo_feed_uses_own_key_and_format_and_keeps_guards():
    from quadkit.events.messages.event import Event
    from quadkit.events.stores.redis_retained import RedisRetainedFeed

    class Memory:
        def __init__(self):
            self.data = {}

        async def get(self, key):
            return self.data.get(key)

        async def set_if_absent(self, key, value, ttl=None):
            if key in self.data:
                return False
            self.data[key] = value
            return True

        async def compare_and_set(self, key, expected, value, ttl=None):
            if self.data.get(key) != expected:
                return False
            self.data[key] = value
            return True

    state, feed_id = Memory(), uuid4()
    mongo, redis = (
        MongoRetainedFeed(state, "same", feed_id),
        RedisRetainedFeed(state, "same", feed_id),
    )
    await mongo.initialize()
    await redis.initialize()
    await mongo.append("a", [Event()])
    assert (await mongo.read_page()).highwater == 1
    assert (await redis.read_page()).highwater == 0
    state.data[mongo._key] = state.data[redis._key]
    with pytest.raises(EventStoreError, match="identity"):
        await mongo.read_page()
    with pytest.raises(EventStoreError, match="cursor can skip"):
        await anext(mongo.subscribe())
