"""Group checkpoint handoff and lease acknowledgement boundaries."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import aiosqlite
import pytest

from quadkit.events.exceptions import EventStoreError
from quadkit.events.messages.event import Event
from quadkit.events.stores.checkpoints import (
    InMemoryCheckpointStore,
    SqlCheckpointStore,
)
from quadkit.events.stores.memory import InMemoryEventStore
from quadkit.events.streaming.subscriber import EventSubscriber, SubscriptionState


async def wait_for(predicate):
    async def poll():
        while not predicate():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(poll(), 5)


async def wait_for_checkpoint(store, name, position):
    async def poll():
        while await store.get_checkpoint(name) != position:
            await asyncio.sleep(0.01)

    await asyncio.wait_for(poll(), 5)


async def shutdown(subscriber):
    await subscriber.stop()


@pytest.mark.asyncio
async def test_two_stale_subscriptions_refresh_checkpoint_after_lease(tmp_path):
    path = tmp_path / "checkpoint.sqlite"
    async with aiosqlite.connect(path) as conn_a, aiosqlite.connect(path) as conn_b:
        await conn_a.execute(
            "CREATE TABLE event_checkpoints (name TEXT PRIMARY KEY, position INTEGER NOT NULL, updated_at TEXT NOT NULL)"
        )
        await conn_a.execute(
            "CREATE TABLE event_checkpoints_locks (name TEXT PRIMARY KEY, owner TEXT NOT NULL, expires_at REAL NOT NULL)"
        )
        await conn_a.commit()
        checkpoints_a, checkpoints_b = (
            SqlCheckpointStore(conn_a),
            SqlCheckpointStore(conn_b),
        )
        store = InMemoryEventStore()
        await store.append("s", [Event(label="a"), Event(label="b")])
        first_seen, second_seen = [], []
        first = EventSubscriber(
            event_store=store,
            checkpoint_store=checkpoints_a,
            checkpoint_interval=1,
            total_partitions=1,
        )
        second = EventSubscriber(
            event_store=store,
            checkpoint_store=checkpoints_b,
            checkpoint_interval=1,
            total_partitions=1,
        )
        first_sub = await first.subscribe(
            "items", lambda e: first_seen.append(e.label), group_id="g", partition=0
        )
        second_sub = await second.subscribe(
            "items", lambda e: second_seen.append(e.label), group_id="g", partition=0
        )
        assert first_sub.position == second_sub.position == 0
        try:
            await first.start()
            await wait_for(lambda: first_sub.position == 2)
            await wait_for_checkpoint(checkpoints_b, "sub:g:items:0", 2)
            await shutdown(first)
            assert first_seen == ["a", "b"]
            assert await checkpoints_b.get_checkpoint("sub:g:items:0") == 2
            # Another consumer was configured before position 2 was persisted.
            # Its lease-time reload skips those already handled events.
            await second.start()
            await wait_for(lambda: second_sub.position == 2)
            assert second_seen == []
            await store.append("s", [Event(label="c")])
            await wait_for(lambda: second_seen == ["c"])
            await wait_for_checkpoint(checkpoints_a, "sub:g:items:0", 3)
            await shutdown(second)
            assert await checkpoints_a.get_checkpoint("sub:g:items:0") == 3
            await checkpoints_b.delete_checkpoint("sub:g:items:0")
            assert await checkpoints_a.get_checkpoint("sub:g:items:0") == 0
        finally:
            await shutdown(first)
            await shutdown(second)


@pytest.mark.asyncio
async def test_group_without_partition_restores_the_same_key_it_saves():
    checkpoints = InMemoryCheckpointStore()
    await checkpoints.save_checkpoint("sub:g:name", 4)
    subscriber = EventSubscriber(
        event_store=InMemoryEventStore(), checkpoint_store=checkpoints
    )
    sub = await subscriber.subscribe("name", lambda _: None, group_id="g")
    assert sub.position == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [None, True, -1, 1.5, "2", []])
async def test_invalid_checkpoint_rejected_before_subscription(value):
    checkpoints = MagicMock()
    checkpoints.get_checkpoint = AsyncMock(return_value=value)
    subscriber = EventSubscriber(
        event_store=InMemoryEventStore(), checkpoint_store=checkpoints
    )
    with pytest.raises(EventStoreError, match="invalid position"):
        await subscriber.subscribe("name", lambda _: None, group_id="g", partition=0)
    assert subscriber.get_subscriptions() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [True, -1, 1.5, "0", None])
async def test_invalid_start_rejected_before_checkpoint_lookup(value):
    checkpoints = MagicMock()
    checkpoints.get_checkpoint = AsyncMock()
    subscriber = EventSubscriber(
        event_store=InMemoryEventStore(), checkpoint_store=checkpoints
    )
    with pytest.raises(ValueError, match="from_position"):
        await subscriber.subscribe(
            "name", lambda _: None, from_position=value, group_id="g", partition=0
        )
    checkpoints.get_checkpoint.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [None, 1, "yes", []])
async def test_malformed_lock_ack_fails_closed_and_attempts_owner_cleanup(result):
    checkpoints = MagicMock()
    checkpoints.get_checkpoint = AsyncMock(return_value=0)
    checkpoints.acquire_lock = AsyncMock(return_value=result)
    checkpoints.release_lock = AsyncMock()
    store = MagicMock()
    store.sequence_cursor_commit_ordered = True
    subscriber = EventSubscriber(event_store=store, checkpoint_store=checkpoints)
    sub = await subscriber.subscribe("name", AsyncMock(), group_id="g", partition=0)
    try:
        await subscriber.start()
        await wait_for(lambda: sub.state is SubscriptionState.ERROR)
        assert checkpoints.get_checkpoint.await_count == 1
        assert checkpoints.release_lock.await_count == 1
        release_args = checkpoints.release_lock.await_args.args
        assert release_args == checkpoints.acquire_lock.await_args.args[:2]
        store.stream_all.assert_not_called()
    finally:
        await shutdown(subscriber)


@pytest.mark.asyncio
async def test_invalid_refresh_releases_lease_without_scanning_or_checkpointing():
    checkpoints = MagicMock()
    checkpoints.get_checkpoint = AsyncMock(side_effect=[0, True])
    checkpoints.acquire_lock = AsyncMock(return_value=True)
    checkpoints.release_lock = AsyncMock()
    checkpoints.save_checkpoint = AsyncMock()
    store = MagicMock()
    store.sequence_cursor_commit_ordered = True
    subscriber = EventSubscriber(event_store=store, checkpoint_store=checkpoints)
    sub = await subscriber.subscribe("name", AsyncMock(), group_id="g", partition=0)
    try:
        await subscriber.start()
        await wait_for(lambda: sub.state is SubscriptionState.ERROR)
        checkpoints.release_lock.assert_awaited_once()
        checkpoints.save_checkpoint.assert_not_awaited()
        store.stream_all.assert_not_called()
    finally:
        await shutdown(subscriber)


@pytest.mark.asyncio
async def test_no_events_do_not_rewrite_an_existing_checkpoint():
    class Tracking(InMemoryCheckpointStore):
        def __init__(self):
            super().__init__()
            self.reads = 0
            self.writes = []
            self.released = asyncio.Event()

        async def save_checkpoint(self, name, position):
            self.writes.append((name, position))
            await super().save_checkpoint(name, position)

        async def release_lock(self, name, owner):
            await super().release_lock(name, owner)
            self.released.set()

    checkpoints = Tracking()
    await checkpoints.save_checkpoint("sub:g:name:0", 4)
    checkpoints.writes.clear()
    subscriber = EventSubscriber(
        event_store=InMemoryEventStore(),
        checkpoint_store=checkpoints,
        total_partitions=1,
    )
    sub = await subscriber.subscribe("name", AsyncMock(), group_id="g", partition=0)
    try:
        await subscriber.start()
        await asyncio.wait_for(checkpoints.released.wait(), 5)
        assert sub.position == 4
        assert checkpoints.writes == []
    finally:
        await shutdown(subscriber)


@pytest.mark.asyncio
async def test_unpartitioned_group_uses_real_sqlite_stream(tmp_path):
    from quadkit.contracts.domain import DomainEvent
    from quadkit.events.stores.sqlite.event_store import SqliteEventStore
    from quadkit.sql.providers.sqlite_provider import SQLiteProvider

    provider = SQLiteProvider(str(tmp_path / "events.sqlite"))
    await provider.connect()
    store = SqliteEventStore(provider=provider)
    await store.connect()
    store.register_event_type("DomainEvent", DomainEvent)
    await store.append("s", [DomainEvent(), DomainEvent()])
    checkpoints = InMemoryCheckpointStore()
    await checkpoints.save_checkpoint("sub:g:all", 1)
    seen = []
    subscriber = EventSubscriber(
        event_store=store, checkpoint_store=checkpoints, checkpoint_interval=1
    )
    sub = await subscriber.subscribe(
        "all", lambda e: seen.append(e.sequence_number), group_id="g"
    )
    try:
        assert sub.position == 1
        assert sub.partition is None
        assert sub.total_partitions is None
        await subscriber.start()
        await wait_for(lambda: len(seen) == 1 or sub.state is SubscriptionState.ERROR)
        assert seen == [2]
        assert sub.state is SubscriptionState.ACTIVE
        assert await checkpoints.get_checkpoint("sub:g:all") == 2
    finally:
        await shutdown(subscriber)
        await provider.disconnect()


@pytest.mark.asyncio
async def test_cancelled_refresh_releases_acquired_owner_lease():
    entered = asyncio.Event()
    checkpoints = MagicMock()

    async def get_checkpoint(_name):
        if not entered.is_set():
            entered.set()
            return 0
        await asyncio.Event().wait()

    checkpoints.get_checkpoint = AsyncMock(side_effect=get_checkpoint)
    checkpoints.acquire_lock = AsyncMock(return_value=True)
    checkpoints.release_lock = AsyncMock()
    checkpoints.save_checkpoint = AsyncMock()
    store = MagicMock()
    store.sequence_cursor_commit_ordered = True
    subscriber = EventSubscriber(event_store=store, checkpoint_store=checkpoints)
    await subscriber.subscribe("name", AsyncMock(), group_id="g", partition=0)
    await subscriber.start()
    try:
        await wait_for(lambda: checkpoints.get_checkpoint.await_count == 2)
    finally:
        await shutdown(subscriber)
    checkpoints.release_lock.assert_awaited_once()
    checkpoints.save_checkpoint.assert_not_awaited()
    store.stream_all.assert_not_called()
