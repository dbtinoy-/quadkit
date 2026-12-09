"""Live PostgreSQL event-stream maintenance against a compatible schema."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import os
from uuid import uuid4

import pytest

from quadkit.contracts.data.sql.database import DeleteResult
from quadkit.contracts.domain import DomainEvent
from quadkit.events.exceptions import EventStoreError
from quadkit.events.stores import PostgresEventStore, PostgresEventStoreConfig
from quadkit.sql.providers.postgres_provider import PostgresProvider

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.environ.get("QUADKIT_TEST_POSTGRES_URL"),
        reason="QUADKIT_TEST_POSTGRES_URL is required",
    ),
]


async def make_table(provider: PostgresProvider, table: str) -> None:
    await provider.execute(
        f'CREATE TABLE "{table}" ('
        "global_sequence BIGSERIAL PRIMARY KEY, "
        "stream_id TEXT NOT NULL, stream_version INTEGER NOT NULL, "
        "event_id TEXT NOT NULL, event_type TEXT NOT NULL, "
        "event_data BYTEA NOT NULL, metadata BYTEA NOT NULL, timestamp TIMESTAMPTZ, "
        "UNIQUE (stream_id, stream_version))"
    )


async def mutate(store: PostgresEventStore, operation: str) -> int:
    if operation == "compact":
        return await store.compact("stream", 2)
    return await store.delete_stream("stream")


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["compact", "delete"])
@pytest.mark.parametrize("mode", ["success", "malformed", "failed", "cancel", "ignore"])
async def test_real_mutations_and_rollback(operation: str, mode: str) -> None:
    suffix = uuid4().hex
    table, function = f"evt_{suffix}", f"ignore_{suffix}"
    provider = PostgresProvider(os.environ["QUADKIT_TEST_POSTGRES_URL"])
    await provider.connect()
    original = provider.execute_delete
    try:
        await make_table(provider, table)
        store = PostgresEventStore(
            PostgresEventStoreConfig(events_table=table), provider
        )
        assert await store.append("stream", [DomainEvent(), DomainEvent()]) == 2
        assert await store.append("other", [DomainEvent()]) == 1
        if mode == "ignore":
            await provider.execute(
                f'CREATE FUNCTION "{function}"() RETURNS trigger LANGUAGE plpgsql AS $$ '
                "BEGIN IF OLD.stream_version = 1 THEN RETURN NULL; "
                "END IF; RETURN OLD; END $$"
            )
            await provider.execute(
                f'CREATE TRIGGER ignore_first BEFORE DELETE ON "{table}" '
                f'FOR EACH ROW EXECUTE FUNCTION "{function}"()'
            )
        elif mode != "success":

            async def after_delete(*args, **kwargs):
                result = await original(*args, **kwargs)
                assert result.affected_rows == 2
                if mode == "cancel":
                    raise asyncio.CancelledError
                if mode == "failed":
                    return DeleteResult(2, 0.0, False, "secret database detail")
                return DeleteResult(True, 0.0, True)

            provider.execute_delete = after_delete
        if mode == "success":
            assert await mutate(store, operation) == 2
            expected = 0
        elif mode == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await mutate(store, operation)
            expected = 2
        else:
            with pytest.raises(EventStoreError) as error:
                await mutate(store, operation)
            assert "secret" not in str(error.value)
            expected = 2
        assert await store.get_events_count("stream") == expected
        assert await store.get_events_count("other") == 1
    finally:
        provider.execute_delete = original
        await provider.execute(f'DROP TABLE IF EXISTS "{table}"')
        await provider.execute(f'DROP FUNCTION IF EXISTS "{function}"()')
        await provider.disconnect()


@pytest.mark.asyncio
async def test_real_partial_compaction_and_missing_stream() -> None:
    table = f"evt_{uuid4().hex}"
    provider = PostgresProvider(os.environ["QUADKIT_TEST_POSTGRES_URL"])
    await provider.connect()
    try:
        await make_table(provider, table)
        store = PostgresEventStore(
            PostgresEventStoreConfig(events_table=table), provider
        )
        await store.append("", [DomainEvent(), DomainEvent()])
        await store.append("other", [DomainEvent()])
        assert await store.compact("", 0) == 0
        assert await store.compact("", 1) == 1
        assert await store.get_stream_version("") == 2
        assert await store.delete_stream("") == 1
        assert await store.delete_stream("") == 0
        assert await store.get_events_count("other") == 1
    finally:
        await provider.execute(f'DROP TABLE IF EXISTS "{table}"')
        await provider.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["compact", "delete"])
async def test_maintenance_waits_for_cooperating_append(operation: str) -> None:
    table = f"evt_{uuid4().hex}"
    first = PostgresProvider(os.environ["QUADKIT_TEST_POSTGRES_URL"])
    second = PostgresProvider(os.environ["QUADKIT_TEST_POSTGRES_URL"])
    task = None
    await first.connect()
    try:
        await second.connect()
        await make_table(first, table)
        store_a = PostgresEventStore(
            PostgresEventStoreConfig(events_table=table), first
        )
        store_b = PostgresEventStore(
            PostgresEventStoreConfig(events_table=table), second
        )
        async with first.transaction():
            assert (
                await store_a.append("stream", [DomainEvent()], expected_version=0) == 1
            )
            task = asyncio.create_task(mutate(store_b, operation))
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(asyncio.shield(task), 0.2)
        assert await asyncio.wait_for(task, 5) == 1
        assert await store_b.get_events_count("stream") == 0
        assert await store_b.get_stream_version("stream") == 0
        assert await store_b.append("stream", [DomainEvent()], expected_version=0) == 1
    finally:
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await second.disconnect()
        await first.execute(f'DROP TABLE IF EXISTS "{table}"')
        await first.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["compact", "delete"])
@pytest.mark.parametrize("cancel", [False, True])
async def test_error_after_commit_leaves_unknown_outcome(
    operation: str, cancel: bool
) -> None:
    table = f"evt_{uuid4().hex}"
    provider = PostgresProvider(os.environ["QUADKIT_TEST_POSTGRES_URL"])
    await provider.connect()
    original = provider.transaction
    try:
        await make_table(provider, table)
        store = PostgresEventStore(
            PostgresEventStoreConfig(events_table=table), provider
        )
        await store.append("stream", [DomainEvent(), DomainEvent()])

        @asynccontextmanager
        async def commit_then_fail(*args, **kwargs):
            async with original(*args, **kwargs):
                yield
            if cancel:
                raise asyncio.CancelledError
            raise RuntimeError("commit response unavailable")

        provider.transaction = commit_then_fail
        if cancel:
            with pytest.raises(asyncio.CancelledError):
                await mutate(store, operation)
        else:
            with pytest.raises(RuntimeError, match="commit response unavailable"):
                await mutate(store, operation)
        provider.transaction = original
        assert await store.get_events_count("stream") == 0
    finally:
        provider.transaction = original
        await provider.execute(f'DROP TABLE IF EXISTS "{table}"')
        await provider.disconnect()
