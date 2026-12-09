"""Live PostgreSQL stream cursors, including the late-commit limitation."""

from __future__ import annotations

import asyncio
import os
from uuid import uuid4

import pytest

from quadkit.contracts.domain import DomainEvent
from quadkit.events.exceptions import EventStoreError
from quadkit.events.stores import PostgresEventStore, PostgresEventStoreConfig
from quadkit.events.stores.checkpoints import InMemoryCheckpointStore
from quadkit.events.streaming.subscriber import EventSubscriber
from quadkit.sql.providers.postgres_provider import PostgresProvider


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.skipif(
    not os.environ.get("QUADKIT_TEST_POSTGRES_URL"),
    reason="QUADKIT_TEST_POSTGRES_URL is required",
)
async def test_late_postgres_commit_can_be_skipped_by_checkpoint() -> None:
    table = f"evt_{uuid4().hex}"
    first = PostgresProvider(os.environ["QUADKIT_TEST_POSTGRES_URL"])
    second = PostgresProvider(os.environ["QUADKIT_TEST_POSTGRES_URL"])
    subscriber = None
    unsafe_iterator = None
    direct_iterator = None
    await first.connect()
    try:
        await second.connect()
        await first.execute(
            f'CREATE TABLE "{table}" ('
            "global_sequence BIGSERIAL PRIMARY KEY, "
            "stream_id TEXT NOT NULL, stream_version INTEGER NOT NULL, "
            "event_id TEXT NOT NULL, event_type TEXT NOT NULL, "
            "event_data BYTEA NOT NULL, metadata BYTEA NOT NULL, timestamp TIMESTAMPTZ, "
            "UNIQUE (stream_id, stream_version))"
        )
        slow = PostgresEventStore(PostgresEventStoreConfig(events_table=table), first)
        fast = PostgresEventStore(PostgresEventStoreConfig(events_table=table), second)
        saved = asyncio.Event()

        class Checkpoints(InMemoryCheckpointStore):
            async def save_checkpoint(self, name: str, position: int) -> None:
                await super().save_checkpoint(name, position)
                if position == 2:
                    saved.set()

        checkpoints = Checkpoints()
        received: list[int] = []

        async def handler(event) -> None:
            received.append(event.sequence_number)

        async with first.transaction():
            # Sequence 1 is allocated but remains invisible to other connections.
            assert await slow.append("slow", [DomainEvent(sequence_number=999)]) == 1
            # Sequence 2 commits before sequence 1, as the streams lock separately.
            assert await fast.append("fast", [DomainEvent(sequence_number=999)]) == 1
            assert [e.sequence_number async for e in fast.stream_all()] == [2]
            with pytest.raises(EventStoreError, match="skip late commits"):
                await anext(fast.subscribe())
            unsafe_iterator = fast.subscribe(allow_unsafe_sequence_cursors=True)
            assert (await anext(unsafe_iterator)).sequence_number == 2
            direct_subscriber = EventSubscriber(
                event_store=fast, allow_unsafe_sequence_cursors=True
            )
            direct_sub = await direct_subscriber.subscribe("direct", handler)
            direct_iterator = direct_subscriber.events(direct_sub.id, batch_size=1)
            assert (await anext(direct_iterator)).sequence_number == 2
            with pytest.raises(EventStoreError, match="Close the direct"):
                await direct_subscriber.start()
            protected = EventSubscriber(event_store=fast, checkpoint_store=checkpoints)
            with pytest.raises(EventStoreError, match="skip late commits"):
                await protected.subscribe("items", handler, group_id="g", partition=0)
            assert await checkpoints.get_checkpoint("sub:g:items:0") == 0
            assert received == []
            # The explicit opt-in reproduces the loss; it does not make it safe.
            subscriber = EventSubscriber(
                event_store=fast,
                checkpoint_store=checkpoints,
                checkpoint_interval=1,
                total_partitions=1,
                allow_unsafe_sequence_cursors=True,
            )
            sub = await subscriber.subscribe(
                "items", handler, group_id="g", partition=0
            )
            await subscriber.start()
            try:
                await asyncio.wait_for(saved.wait(), 10)
                assert sub.position == 2
                assert received == [2]
                assert await checkpoints.get_checkpoint("sub:g:items:0") == 2
            finally:
                await subscriber.stop()
        # The late commit exists, but cursor 2 cannot see its earlier sequence.
        assert [e.sequence_number async for e in fast.stream_all()] == [1, 2]
        assert [e.sequence_number async for e in fast.stream_all(from_position=2)] == []
        with pytest.raises(StopAsyncIteration):
            await anext(direct_iterator)
        assert direct_sub.position == 2
        # The opted-in polling iterator queries after 2 and misses the late commit.
        queried = asyncio.Event()
        original_query = second.execute_query

        async def observe_query(sql, params=None):
            result = await original_query(sql, params)
            if params == [2, 100]:
                assert result.rows == []
                queried.set()
            return result

        second.execute_query = observe_query
        poll = asyncio.create_task(anext(unsafe_iterator))
        try:
            await asyncio.wait_for(queried.wait(), 10)
            assert not poll.done()
        finally:
            poll.cancel()
            await asyncio.gather(poll, return_exceptions=True)
            second.execute_query = original_query
        resumed = await EventSubscriber(
            event_store=fast,
            checkpoint_store=checkpoints,
            total_partitions=1,
            allow_unsafe_sequence_cursors=True,
        ).subscribe("items", handler, group_id="g", partition=0)
        assert resumed.position == 2
    finally:
        if direct_iterator is not None:
            await direct_iterator.aclose()
        if unsafe_iterator is not None:
            await unsafe_iterator.aclose()
        await second.disconnect()
        await first.execute(f'DROP TABLE IF EXISTS "{table}"')
        await first.disconnect()
