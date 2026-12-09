"""SQLite registry configuration and real provider lifecycle."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.contracts.data.sql.database import DatabaseProviderProtocol
from quadkit.events.config import EventsConfig, SqliteConfig
from quadkit.events.di.sub_providers.store_provider import StoreSubProvider
from quadkit.events.messages.event import Event
from quadkit.events.stores.registry import EventStoreRegistry
from quadkit.events.types import EventStoreBackend
from quadkit.sql.providers.sqlite_provider import SQLiteProvider


@pytest.mark.asyncio
async def test_registry_sqlite_real_restart_uses_injected_provider(tmp_path):
    path = str(tmp_path / "events.sqlite")
    config = EventsConfig(
        event_store_backend=EventStoreBackend.SQLITE,
        sqlite=SqliteConfig(events_table="registry_events"),
    )
    registry = EventStoreRegistry.with_defaults()
    provider = SQLiteProvider(path)
    await provider.connect()
    resolver = MagicMock()
    resolver.resolve = AsyncMock(return_value=provider)
    try:
        store = await registry.create("sqlite", config, resolver)
        resolver.resolve.assert_awaited_once_with(DatabaseProviderProtocol)
        await store.connect()
        store.register_event_type("Event", Event)
        assert await store.append("a", [Event(label="persisted")]) == 1
    finally:
        await provider.disconnect()
    provider2 = SQLiteProvider(path)
    await provider2.connect()
    try:
        resolver.resolve = AsyncMock(return_value=provider2)
        reopened = await registry.create("sqlite", config, resolver)
        await reopened.connect()
        reopened.register_event_type("Event", Event)
        assert [event.label async for event in reopened.stream_all()] == ["persisted"]
    finally:
        await provider2.disconnect()


@pytest.mark.asyncio
async def test_factory_rejects_missing_config_or_container_before_resolution():
    registry = EventStoreRegistry.with_defaults()
    resolver = MagicMock()
    resolver.resolve = AsyncMock()
    with pytest.raises(ValueError, match="config is missing"):
        await registry.create("sqlite", EventsConfig(), resolver)
    resolver.resolve.assert_not_awaited()
    with pytest.raises(ValueError, match="container"):
        await registry.create("sqlite", EventsConfig(sqlite=SqliteConfig()), None)


def test_sqlite_store_creation_defers_for_missing_provider():
    sub = StoreSubProvider(
        EventsConfig(
            event_store_backend=EventStoreBackend.SQLITE, sqlite=SqliteConfig()
        )
    )
    container = MagicMock()
    container.has.return_value = False
    assert sub._can_defer_creation("sqlite", container)
    container.has.assert_called_once_with(DatabaseProviderProtocol)
    container.has.return_value = True
    assert not sub._can_defer_creation("sqlite", container)


@pytest.mark.asyncio
async def test_deferred_sqlite_setup_builds_when_provider_is_registered(tmp_path):
    provider = SQLiteProvider(str(tmp_path / "deferred.sqlite"))
    await provider.connect()
    try:
        config = EventsConfig(
            event_store_backend=EventStoreBackend.SQLITE, sqlite=SqliteConfig()
        )
        sub = StoreSubProvider(config)
        container = MagicMock()
        container.has.return_value = False
        container.resolve = AsyncMock(return_value=provider)
        await sub.setup(container)
        assert sub.event_store is None
        assert await sub.ensure_store(container) is None
        container.has.return_value = True
        store = await sub.ensure_store(container)
        await store.connect()
        assert await store.append("s", [Event()]) == 1
        assert await sub.ensure_store(container) is store
        container.resolve.assert_awaited_once_with(DatabaseProviderProtocol)
        await sub.teardown()
    finally:
        await provider.disconnect()
