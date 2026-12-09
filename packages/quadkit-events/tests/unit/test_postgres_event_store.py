"""Live PostgreSQL allocation tests; BIGSERIAL is not a commit-order cursor.

Requires QUADKIT_TEST_POSTGRES_URL. Each test owns a fresh uniquely named table
and providers; no shared application tables are truncated or dropped.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import os
from uuid import uuid4

import pytest
import pytest_asyncio

from quadkit.contracts.domain import DomainEvent
from quadkit.events.stores import PostgresEventStore, PostgresEventStoreConfig
from quadkit.sql.providers.postgres_provider import PostgresProvider

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("QUADKIT_TEST_POSTGRES_URL"),
        reason="QUADKIT_TEST_POSTGRES_URL is required",
    ),
]


@pytest_asyncio.fixture
async def pg_store() -> AsyncIterator[tuple[PostgresEventStore, str]]:
    table = f"evt_alloc_{uuid4().hex}"
    provider = PostgresProvider(os.environ["QUADKIT_TEST_POSTGRES_URL"])
    await provider.connect()
    try:
        await provider.execute(
            f'CREATE TABLE "{table}" ('
            "global_sequence BIGSERIAL PRIMARY KEY, "
            "stream_id TEXT NOT NULL, stream_version INTEGER NOT NULL, "
            "event_id TEXT NOT NULL, event_type TEXT NOT NULL, "
            "event_data BYTEA NOT NULL, metadata BYTEA NOT NULL, "
            "timestamp TIMESTAMPTZ, UNIQUE (stream_id, stream_version))"
        )
        yield (
            PostgresEventStore(PostgresEventStoreConfig(events_table=table), provider),
            table,
        )
    finally:
        await provider.execute(f'DROP TABLE IF EXISTS "{table}"')
        await provider.disconnect()


async def test_sequential_writes_receive_distinct_global_sequences(pg_store):
    store, _ = pg_store
    assert await store.append("order", [DomainEvent()], expected_version=0) == 1
    assert await store.append("payment", [DomainEvent()], expected_version=0) == 1
    positions = [event.sequence_number async for event in store.stream_all()]
    assert positions == [1, 2]
    assert store.sequence_cursor_commit_ordered is False


async def test_independent_concurrent_writers_allocate_unique_sequences(pg_store):
    store, table = pg_store
    providers = [
        PostgresProvider(os.environ["QUADKIT_TEST_POSTGRES_URL"]) for _ in range(10)
    ]
    try:
        await asyncio.gather(*(provider.connect() for provider in providers))
        stores = [
            PostgresEventStore(PostgresEventStoreConfig(events_table=table), provider)
            for provider in providers
        ]
        results = await asyncio.gather(
            *(
                writer.append(f"stream-{i}", [DomainEvent()], expected_version=0)
                for i, writer in enumerate(stores)
            )
        )
        assert results == [1] * len(stores)
        positions = [
            event.sequence_number async for event in store.stream_all(batch_size=3)
        ]
        assert positions == list(range(1, 11))
    finally:
        await asyncio.gather(*(provider.disconnect() for provider in providers))


async def test_stream_pages_sort_visible_rows_by_allocated_sequence(pg_store):
    store, _ = pg_store
    for name in ("order1", "payment", "order2"):
        await store.append(name, [DomainEvent()])
    positions = [
        event.sequence_number async for event in store.stream_all(batch_size=1)
    ]
    assert positions == [1, 2, 3]
    assert [
        event.sequence_number async for event in store.stream_all(from_position=1)
    ] == [2, 3]


async def test_a_sequence_cursor_can_skip_a_late_committing_writer(pg_store):
    reader, table = pg_store
    first = PostgresProvider(os.environ["QUADKIT_TEST_POSTGRES_URL"])
    await first.connect()
    try:
        slow = PostgresEventStore(PostgresEventStoreConfig(events_table=table), first)
        async with first.transaction():
            assert await slow.append("slow", [DomainEvent()]) == 1
            assert await reader.append("fast", [DomainEvent()]) == 1
            visible = [event.sequence_number async for event in reader.stream_all()]
            assert visible == [2]
        # The slow event commits later at position 1; cursor 2 cannot see it.
        assert [
            event.sequence_number async for event in reader.stream_all(from_position=2)
        ] == []
        assert [event.sequence_number async for event in reader.stream_all()] == [1, 2]
        assert reader.sequence_cursor_commit_ordered is False
    finally:
        await first.disconnect()
