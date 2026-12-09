"""Exercise migration against real SQLite and expose representation limits."""

import pytest

from quadkit.events.messages.event import Event
from quadkit.events.stores.memory import InMemoryEventStore
from quadkit.events.stores.migration import migrate_store, verify_migration
from quadkit.events.stores.sqlite.event_store import SqliteEventStore
from quadkit.sql.providers.sqlite_provider import SQLiteProvider


@pytest.mark.asyncio
async def test_memory_to_sqlite_preserves_observed_interleaving(tmp_path):
    provider = SQLiteProvider(str(tmp_path / "events.sqlite"))
    await provider.connect()
    try:
        target = SqliteEventStore(provider=provider)
        await target.connect()
        target.register_event_type("Event", Event)
        source = InMemoryEventStore()
        await source.append("alpha", [Event(label="first")])
        await source.append("beta", [Event(label="second")])
        await source.append("alpha", [Event(label="third")])
        result = await migrate_store(source, target, batch_size=2)
        assert result.success
        assert (result.events_migrated, result.streams_migrated) == (3, 2)
        rows = [event async for event in target.stream_all()]
        assert [event.label for event in rows] == ["first", "second", "third"]
        assert [event.sequence_number for event in rows] == [1, 2, 3]
        assert await verify_migration(source, target) == (True, [])
        # Same row count, changed dynamic payload: verification must detect it.
        changed = await provider.execute_query(
            "UPDATE events SET event_data = replace(event_data, 'first', 'changed') "
            "WHERE global_sequence = 1 RETURNING global_sequence"
        )
        assert changed.success
        verified, errors = await verify_migration(source, target)
        assert not verified
        assert errors == ["Event mismatch at ordinal 1"]
    finally:
        await provider.disconnect()
