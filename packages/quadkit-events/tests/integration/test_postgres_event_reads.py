"""Production-provider PostgreSQL read boundaries on a compatible test schema."""

from __future__ import annotations

import os
from uuid import uuid4

import pytest

from quadkit.contracts.core import HealthStatus
from quadkit.contracts.data.sql.database import QueryResult
from quadkit.contracts.domain import DomainEvent
from quadkit.events.exceptions import EventStoreError
from quadkit.events.stores import PostgresEventStore, PostgresEventStoreConfig
from quadkit.sql.providers.postgres_provider import PostgresProvider


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.skipif(
    not os.environ.get("QUADKIT_TEST_POSTGRES_URL"),
    reason="QUADKIT_TEST_POSTGRES_URL is required",
)
async def test_postgres_real_reads_and_reported_failures() -> None:
    table = f"evt_{uuid4().hex}"
    provider = PostgresProvider(os.environ["QUADKIT_TEST_POSTGRES_URL"])
    await provider.connect()
    original_query = provider.execute_query
    try:
        await provider.execute(
            f'CREATE TABLE "{table}" ('
            "global_sequence BIGSERIAL PRIMARY KEY, "
            "stream_id TEXT NOT NULL, stream_version INTEGER NOT NULL, "
            "event_id TEXT NOT NULL, event_type TEXT NOT NULL, "
            "event_data BYTEA NOT NULL, metadata BYTEA NOT NULL, timestamp TIMESTAMPTZ, "
            "UNIQUE (stream_id, stream_version))"
        )
        store = PostgresEventStore(
            PostgresEventStoreConfig(events_table=table), provider
        )
        first, second = (
            DomainEvent(sequence_number=999),
            DomainEvent(sequence_number=999),
        )
        assert await store.append("", [first]) == 1
        assert await store.append("other", [second]) == 1
        assert await store.get_events_count("") == 1
        assert await store.get_events_count() == 2
        assert set(await store.get_stream_ids()) == {"", "other"}
        assert len(await store.read("")) == 1
        assert len(await store.find_by_type("DomainEvent")) == 2
        assert len(await store.get_stored_events_since()) == 2
        assert [
            e.sequence_number async for e in store.stream_by_type(["DomainEvent"])
        ] == [1, 2]
        assert [
            e.sequence_number async for e in store.stream_by_type(["DomainEvent"], 1)
        ] == [2]
        assert [e.sequence_number async for e in store.stream_all(batch_size=1)] == [
            1,
            2,
        ]
        assert [e.sequence_number async for e in store.stream_all(from_position=1)] == [
            2
        ]
        assert (await store.read(""))[0].sequence_number == 999
        left = [
            e
            async for e in store.stream_all(
                batch_size=1, partition=0, total_partitions=2
            )
        ]
        right = [
            e
            async for e in store.stream_all(
                batch_size=1, partition=1, total_partitions=2
            )
        ]
        assert sorted(e.sequence_number for e in left + right) == [1, 2]
        health = await store.health_check()
        assert health.status is HealthStatus.HEALTHY
        assert health.details["event_count"] == 2

        async def failed_query(sql, params=None):
            result = await original_query(sql, params)
            if f'FROM "{table}"' in sql:
                return QueryResult(
                    result.rows,
                    result.row_count,
                    result.execution_time,
                    False,
                    "private detail",
                )
            return result

        provider.execute_query = failed_query
        with pytest.raises(EventStoreError, match="read PostgreSQL event stream"):
            await store.read("")
        with pytest.raises(EventStoreError, match="stream PostgreSQL"):
            _ = [e async for e in store.stream_all()]
        health = await store.health_check()
        assert health.status is HealthStatus.UNHEALTHY
        assert "private detail" not in str(health.to_dict())
    finally:
        provider.execute_query = original_query
        await provider.execute(f'DROP TABLE IF EXISTS "{table}"')
        await provider.disconnect()


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.skipif(
    not os.environ.get("QUADKIT_TEST_POSTGRES_URL"),
    reason="QUADKIT_TEST_POSTGRES_URL is required",
)
async def test_partition_hash_minimum_integer_and_existing_mapping() -> None:
    schema = f"partition_{uuid4().hex}"
    provider = PostgresProvider(os.environ["QUADKIT_TEST_POSTGRES_URL"])
    await provider.connect()
    try:
        await provider.execute(f'CREATE SCHEMA "{schema}"')
        # Simulate the rare minimum HASHTEXT result while preserving real hashes
        # for all other streams. The production query resolves this test function.
        await provider.execute(
            f'CREATE FUNCTION "{schema}".hashtext(text) RETURNS integer '
            "LANGUAGE SQL IMMUTABLE STRICT AS $$ SELECT CASE WHEN $1 = 'min-value' "
            "THEN '-2147483648'::integer ELSE pg_catalog.hashtext($1) END $$"
        )
        await provider.execute(f'SET search_path TO "{schema}", pg_catalog')
        await provider.execute(
            'CREATE TABLE "events" ('
            "global_sequence BIGSERIAL PRIMARY KEY, "
            "stream_id TEXT NOT NULL, stream_version INTEGER NOT NULL, "
            "event_id TEXT NOT NULL, event_type TEXT NOT NULL, "
            "event_data BYTEA NOT NULL, metadata BYTEA NOT NULL, timestamp TIMESTAMPTZ, "
            "UNIQUE (stream_id, stream_version))"
        )
        store = PostgresEventStore(
            PostgresEventStoreConfig(events_table="events"), provider
        )
        names = ["min-value", "alpha", "beta", "gamma"]
        for name in names:
            await store.append(name, [DomainEvent()])
        expected = await provider.execute_query(
            "SELECT stream_id, ABS(hashtext(stream_id)::bigint) % 5 AS p FROM events"
        )
        original = await provider.execute_query(
            "SELECT stream_id, ABS(pg_catalog.hashtext(stream_id)) % 5 AS p FROM events WHERE stream_id != $1",
            ["min-value"],
        )
        assignments = {row["stream_id"]: row["p"] for row in expected.rows}
        assert assignments["min-value"] == 2147483648 % 5
        assert {row["stream_id"]: row["p"] for row in original.rows} == {
            name: assignments[name] for name in names if name != "min-value"
        }
        for partition in range(5):
            actual = [
                event.aggregate_id
                async for event in store.stream_all(
                    batch_size=1, partition=partition, total_partitions=5
                )
            ]
            assert set(actual) == {
                name for name in names if assignments[name] == partition
            }
    finally:
        await provider.execute("SET search_path TO public, pg_catalog")
        await provider.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        await provider.disconnect()
