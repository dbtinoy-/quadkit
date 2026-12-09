"""Live PostgreSQL insert acknowledgements and outbox transaction rollback.

This uses a compatible test schema, not a migration or PostgreSQL relay test.
"""

from __future__ import annotations

import asyncio
import os
from uuid import uuid4

import pytest

from quadkit.contracts.domain import DomainEvent
from quadkit.events.exceptions import EventStoreError
from quadkit.events.stores import (
    OutboxEventStore,
    PostgresEventStore,
    PostgresEventStoreConfig,
)
from quadkit.sql.providers.postgres_provider import PostgresProvider


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.skipif(
    not os.environ.get("QUADKIT_TEST_POSTGRES_URL"),
    reason="QUADKIT_TEST_POSTGRES_URL is required",
)
@pytest.mark.parametrize("ignored", ["none", "events", "outbox"])
async def test_postgres_staging_rejects_suppressed_second_insert(ignored: str) -> None:
    suffix = uuid4().hex
    events_table = f"evt_{suffix}"
    outbox_table = f"out_{suffix}"
    function = f"ignore_{suffix}"
    provider = PostgresProvider(os.environ["QUADKIT_TEST_POSTGRES_URL"])
    await provider.connect()
    first, second = DomainEvent(), DomainEvent()
    try:
        await provider.execute(
            f'CREATE TABLE "{events_table}" ('
            "stream_id TEXT NOT NULL, stream_version INTEGER NOT NULL, "
            "event_id TEXT NOT NULL, event_type TEXT NOT NULL, "
            "event_data BYTEA NOT NULL, metadata BYTEA NOT NULL, timestamp TIMESTAMPTZ, "
            "UNIQUE (stream_id, stream_version))"
        )
        await provider.execute(
            f'CREATE TABLE "{outbox_table}" ('
            "event_id TEXT PRIMARY KEY, event_type TEXT NOT NULL, event_data TEXT NOT NULL, "
            "metadata TEXT NOT NULL, timestamp TEXT NOT NULL, status TEXT NOT NULL)"
        )
        if ignored != "none":
            table = events_table if ignored == "events" else outbox_table
            await provider.execute(
                f'CREATE FUNCTION "{function}"() RETURNS trigger LANGUAGE plpgsql AS $$ '
                f"BEGIN IF NEW.event_id = '{second.event_id}' THEN RETURN NULL; "
                "END IF; RETURN NEW; END $$"
            )
            await provider.execute(
                f'CREATE TRIGGER ignore_second BEFORE INSERT ON "{table}" '
                f'FOR EACH ROW EXECUTE FUNCTION "{function}"()'
            )
        inner = PostgresEventStore(
            PostgresEventStoreConfig(events_table=events_table), provider
        )
        outbox = OutboxEventStore(inner, outbox_table=outbox_table)
        if ignored == "none":
            assert await outbox.append("orders", [first, second]) == 2
            expected = 2
        else:
            with pytest.raises(EventStoreError, match="Could not write"):
                await outbox.append("orders", [first, second])
            expected = 0
        for table in (events_table, outbox_table):
            result = await provider.execute_query(
                f'SELECT count(*) AS n FROM "{table}"'
            )
            assert result.rows == [{"n": expected}]
    finally:
        await provider.execute(f'DROP TABLE IF EXISTS "{outbox_table}"')
        await provider.execute(f'DROP TABLE IF EXISTS "{events_table}"')
        await provider.execute(f'DROP FUNCTION IF EXISTS "{function}"()')
        await provider.disconnect()


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.skipif(
    not os.environ.get("QUADKIT_TEST_POSTGRES_URL"),
    reason="QUADKIT_TEST_POSTGRES_URL is required",
)
async def test_postgres_stream_lock_and_version_with_independent_providers() -> None:
    from quadkit.events.exceptions import ConcurrencyError

    suffix = uuid4().hex
    events_table, outbox_table = f"evt_{suffix}", f"out_{suffix}"
    first = PostgresProvider(os.environ["QUADKIT_TEST_POSTGRES_URL"])
    second = PostgresProvider(os.environ["QUADKIT_TEST_POSTGRES_URL"])
    task = None
    await first.connect()
    try:
        await second.connect()
        await first.execute(
            f'CREATE TABLE "{events_table}" ('
            "stream_id TEXT NOT NULL, stream_version INTEGER NOT NULL, "
            "event_id TEXT NOT NULL, event_type TEXT NOT NULL, "
            "event_data BYTEA NOT NULL, metadata BYTEA NOT NULL, timestamp TIMESTAMPTZ, "
            "UNIQUE (stream_id, stream_version))"
        )
        await first.execute(
            f'CREATE TABLE "{outbox_table}" ('
            "event_id TEXT PRIMARY KEY, event_type TEXT NOT NULL, event_data TEXT NOT NULL, "
            "metadata TEXT NOT NULL, timestamp TEXT NOT NULL, status TEXT NOT NULL)"
        )
        store_a = PostgresEventStore(
            PostgresEventStoreConfig(events_table=events_table), first
        )
        store_b = PostgresEventStore(
            PostgresEventStoreConfig(events_table=events_table), second
        )
        outbox_a = OutboxEventStore(store_a, outbox_table)
        outbox_b = OutboxEventStore(store_b, outbox_table)
        assert await store_b.get_stream_version("stream") == 0
        assert await store_b.append("stream", []) == 0
        async with first.transaction():
            assert (
                await outbox_a.append("stream", [DomainEvent()], expected_version=0)
                == 1
            )
            task = asyncio.create_task(
                outbox_b.append("stream", [DomainEvent()], expected_version=0)
            )
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(asyncio.shield(task), 0.2)
        with pytest.raises(ConcurrencyError):
            await asyncio.wait_for(task, 5)
        assert await store_b.get_stream_version("stream") == 1
        for table in (events_table, outbox_table):
            result = await first.execute_query(f'SELECT count(*) AS n FROM "{table}"')
            assert result.rows == [{"n": 1}]
        assert await store_b.append("plain", [DomainEvent()], expected_version=0) == 1
        assert await store_a.get_stream_version("plain") == 1
    finally:
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await second.disconnect()
        await first.execute(f'DROP TABLE IF EXISTS "{outbox_table}"')
        await first.execute(f'DROP TABLE IF EXISTS "{events_table}"')
        await first.disconnect()
