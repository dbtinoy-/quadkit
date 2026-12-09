"""Migration rejects silent loss and verifies more than counts."""

from copy import deepcopy

import pytest

from quadkit.events.messages.event import Event
from quadkit.events.stores.memory import InMemoryEventStore
from quadkit.events.stores.migration import migrate_store, verify_migration


async def events(store):
    return [event async for event in store.stream_all()]


@pytest.mark.asyncio
async def test_interleaved_streams_preserve_global_order_and_values():
    source, target = InMemoryEventStore(), InMemoryEventStore()
    await source.append("a", [Event(data={"n": 1})])
    await source.append("b", [Event(data={"n": 2})])
    await source.append("a", [Event(data={"n": 3})])
    result = await migrate_store(source, target, batch_size=2)
    assert result.success
    assert (result.events_migrated, result.streams_migrated) == (3, 2)
    assert [event.stream_id for event in await events(target)] == ["a", "b", "a"]
    assert await verify_migration(source, target) == (True, [])


@pytest.mark.asyncio
async def test_equal_counts_cannot_hide_payload_or_order_changes():
    source, target = InMemoryEventStore(), InMemoryEventStore()
    first, second = Event(data={"value": "one"}), Event(data={"value": "two"})
    await source.append("a", [first])
    await source.append("b", [second])
    changed = deepcopy(first)
    object.__setattr__(changed, "data", {"value": "other"})
    await target.append("a", [changed])
    await target.append("b", [second])
    ok, errors = await verify_migration(source, target)
    assert not ok
    assert errors == ["Event mismatch at ordinal 1"]
    swapped = InMemoryEventStore()
    await swapped.append("b", [second])
    await swapped.append("a", [first])
    assert not (await verify_migration(source, swapped))[0]


@pytest.mark.asyncio
async def test_unsupported_values_do_not_verify_as_equal():
    source, target = InMemoryEventStore(), InMemoryEventStore()

    class Unsupported:
        pass

    event = Event(payload=Unsupported())
    await source.append("a", [event])
    await target.append("a", [event])
    assert await verify_migration(source, target) == (
        False,
        ["Event at ordinal 1 cannot be verified"],
    )


@pytest.mark.asyncio
async def test_existing_target_and_missing_metadata_fail_closed():
    source, target = InMemoryEventStore(), InMemoryEventStore()
    await source.append("a", [Event()])
    await target.append("other", [Event()])
    result = await migrate_store(source, target)
    assert not result.success
    assert result.events_migrated == 0
    assert len(await events(target)) == 1

    class BadSource:
        async def stream_all(self, **kwargs):
            yield Event()

    empty = InMemoryEventStore()
    result = await migrate_store(BadSource(), empty)
    assert not result.success
    assert not await events(empty)


@pytest.mark.asyncio
async def test_lost_write_ack_reports_unknown_without_counting_committed_event():
    source = InMemoryEventStore()
    await source.append("private-stream", [Event()])

    class LostReply(InMemoryEventStore):
        async def append(self, stream_id, values, expected_version=None):
            await super().append(stream_id, values, expected_version)
            raise RuntimeError("private secret")

    target = LostReply()
    result = await migrate_store(source, target)
    assert not result.success
    assert result.events_migrated == 0
    assert "private" not in str(result.errors)
    assert len(await events(target)) == 1


@pytest.mark.asyncio
async def test_reject_invalid_parameters_and_self_migration():
    source = InMemoryEventStore()
    with pytest.raises(ValueError, match="different"):
        await migrate_store(source, source)
    for size in (True, 0, -1, 1.5):
        with pytest.raises(ValueError, match="batch_size"):
            await migrate_store(source, InMemoryEventStore(), batch_size=size)


@pytest.mark.asyncio
async def test_known_unsafe_postgres_and_redis_cursors_refused_without_io():
    from unittest.mock import MagicMock

    from quadkit.events.config import PostgresEventStoreConfig
    from quadkit.events.stores.postgres.event_store import PostgresEventStore
    from quadkit.events.stores.redis import RedisEventStore

    safe = InMemoryEventStore()
    postgres = PostgresEventStore(PostgresEventStoreConfig(), MagicMock())
    redis = RedisEventStore(MagicMock())
    for unsafe in (postgres, redis):
        with pytest.raises(ValueError, match="unsafe global event cursor"):
            await migrate_store(unsafe, safe)
        with pytest.raises(ValueError, match="unsafe global event cursor"):
            await migrate_store(safe, unsafe)
        assert await verify_migration(safe, unsafe) == (
            False,
            ["Known unsafe global event cursor cannot be verified"],
        )


@pytest.mark.asyncio
async def test_noncontiguous_version_aborts_after_acknowledged_prefix():
    source = InMemoryEventStore()
    await source.append("a", [Event(label="first"), Event(label="second")])
    records = await events(source)
    object.__setattr__(records[1], "version", 9)

    class Broken:
        async def stream_all(self, **kwargs):
            for item in records:
                yield item

    target = InMemoryEventStore()
    result = await migrate_store(Broken(), target)
    assert not result.success
    assert result.events_migrated == 1
    assert [event.label for event in await events(target)] == ["first"]


@pytest.mark.asyncio
async def test_dry_run_does_not_write_or_check_existing_target():
    source, target = InMemoryEventStore(), InMemoryEventStore()
    await source.append("a", [Event()])
    await target.append("other", [Event()])
    before = await events(target)
    result = await migrate_store(source, target, dry_run=True)
    assert result.success
    assert result.events_migrated == 1
    assert await events(target) == before


@pytest.mark.asyncio
async def test_verify_closes_iterators_after_mismatch():
    closed = []

    class One:
        def __init__(self, label):
            self.label = label

        async def stream_all(self):
            try:
                yield Event(label=self.label)
            finally:
                closed.append(self.label)

    assert not (await verify_migration(One("first"), One("second")))[0]
    assert closed == ["first", "second"]
