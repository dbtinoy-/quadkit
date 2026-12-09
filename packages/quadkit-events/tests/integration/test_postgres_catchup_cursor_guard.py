"""Real PostgreSQL catch-up guard and explicit lossy opt-in."""

import asyncio
import os
from uuid import uuid4

import pytest

from quadkit.contracts.domain import DomainEvent
from quadkit.events.exceptions import EventStoreError
from quadkit.events.reactive import from_bus, from_store
from quadkit.events.stores import PostgresEventStore, PostgresEventStoreConfig
from quadkit.events.streaming.dispatcher import StreamDispatcher
from quadkit.sql.providers.postgres_provider import PostgresProvider


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.skipif(
    not os.environ.get("QUADKIT_TEST_POSTGRES_URL"), reason="PostgreSQL required"
)
async def test_late_commit_is_not_made_safe_by_explicit_catchup_opt_in():
    table = f"evt_{uuid4().hex}"
    first = PostgresProvider(os.environ["QUADKIT_TEST_POSTGRES_URL"])
    second = PostgresProvider(os.environ["QUADKIT_TEST_POSTGRES_URL"])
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
        dispatcher = StreamDispatcher()
        received = []
        async with first.transaction():
            await slow.append("late", [DomainEvent()])
            await fast.append("early", [DomainEvent()])
            with pytest.raises(EventStoreError, match="skip events"):
                await dispatcher.subscribe_catchup(received.append, fast)
            with pytest.raises(EventStoreError, match="skip events"):
                from_bus(dispatcher, fast)
            with pytest.raises(EventStoreError, match="skip events"):
                from_store(fast)
            assert dispatcher.stats.active_subscribers == 0
            sub = await dispatcher.subscribe_catchup(
                received.append, fast, allow_unsafe_sequence_cursors=True
            )
            assert [e.sequence_number for e in received] == [2]
            assert dispatcher.unsubscribe(sub)
            iterator = from_bus(
                dispatcher, fast, allow_unsafe_sequence_cursors=True
            ).__aiter__()
            assert (await asyncio.wait_for(anext(iterator), 2)).sequence_number == 2
            await iterator.aclose()
        assert [e.sequence_number async for e in fast.stream_all()] == [1, 2]
        resumed = from_store(fast, from_position=2, allow_unsafe_sequence_cursors=True)
        assert [event async for event in resumed] == []
        assert dispatcher.stats.active_subscribers == 0
    finally:
        await second.disconnect()
        await first.execute(f'DROP TABLE IF EXISTS "{table}"')
        await first.disconnect()
