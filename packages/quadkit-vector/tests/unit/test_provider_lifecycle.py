from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from quadkit.contracts.data.vector.protocols import (
    VectorCollectionProtocol,
    VectorStoreProtocol,
)
from quadkit.di.provider import ProviderState
from quadkit.vector.config import VectorConfig
from quadkit.vector.di.provider import VectorProvider


class _RegistrarStub:
    def __init__(self) -> None:
        self.calls: list[tuple[object, object, dict[str, object]]] = []

    def singleton(self, service_type: object, instance: object = None, **kwargs: object) -> None:
        self.calls.append((service_type, instance, kwargs))


def test_vector_provider_initializes_provider_base_state() -> None:
    provider = VectorProvider()

    assert provider.state == ProviderState.CREATED


@pytest.mark.asyncio
async def test_register_registers_config_and_vector_store_binding() -> None:
    provider = VectorProvider(config=VectorConfig(backend="memory"))
    container = _RegistrarStub()

    await provider.register(container)

    registered_types = [call[0] for call in container.calls]
    assert VectorConfig in registered_types
    assert VectorStoreProtocol in registered_types
    # VectorModule.configure()/.stub() declares VectorCollectionProtocol in
    # its exports=[...] list; register() must actually bind a container
    # key for it (previously only VectorStoreProtocol was bound, making
    # VectorCollectionProtocol unresolvable despite being an advertised
    # export).
    assert VectorCollectionProtocol in registered_types


@pytest.mark.asyncio
async def test_vector_collection_protocol_resolves_to_default_collection() -> None:
    """VectorCollectionProtocol should resolve to the configured default collection.

    Regression test for a gap where VectorCollectionProtocol was declared
    in the module's exports but never bound in the DI container, causing
    UnresolvableDependencyError for any consumer depending on it.
    """
    provider = VectorProvider(config=VectorConfig(backend="memory", collection_name="docs"))
    mock_store = AsyncMock()
    default_collection = object()
    mock_store.get_collection.return_value = default_collection
    provider._store = mock_store

    resolved = await provider._resolve_default_collection()

    assert resolved is default_collection
    mock_store.get_collection.assert_awaited_once_with("docs")


@pytest.mark.asyncio
async def test_boot_and_shutdown_manage_store_lifecycle() -> None:
    from unittest.mock import MagicMock, patch

    provider = VectorProvider(config=VectorConfig(backend="memory"))
    mock_store = AsyncMock()
    container = MagicMock()

    with patch("quadkit.vector.backends.memory.MemoryVectorStore", return_value=mock_store):
        await provider.boot(container)

    await provider.shutdown()

    mock_store.connect.assert_awaited_once()
    mock_store.disconnect.assert_awaited_once()
