"""The AI-layer vector store must be registrable, not just connectable.

`quadkit-ai-rag` retrieval, the memory vector backend and generated agent
retrieval tools all resolve ``DocumentVectorStoreProtocol``. ``VectorProvider``
only ever registered the infra protocol, so those consumers silently resolved
``None`` in every generated app while a real store was connected and serving.
"""

from __future__ import annotations

from typing import Any

import pytest

from quadkit.contracts.ai.vector import DocumentVectorStoreProtocol
from quadkit.contracts.data.vector.protocols import VectorStoreProtocol
from quadkit.vector.config import VectorConfig
from quadkit.vector.di.provider import VectorProvider


class _FakeContainer:
    """A registrar that records what was registered and with what."""

    def __init__(self) -> None:
        self.singletons: dict[Any, Any] = {}

    def singleton(self, token: Any, factory: Any = None, **_kw: Any) -> None:
        self.singletons[token] = factory

    def bind(self, token: Any, instance: Any, **_kw: Any) -> None:
        self.singletons[token] = instance


@pytest.mark.asyncio
async def test_register_binds_the_ai_layer_store_protocol() -> None:
    provider = VectorProvider(config=VectorConfig(backend="memory"))
    container = _FakeContainer()

    await provider.register(container)  # type: ignore[arg-type]

    assert VectorStoreProtocol in container.singletons
    assert DocumentVectorStoreProtocol in container.singletons, (
        "without this binding every AI-layer consumer in a generated app "
        "resolves None even though the vector store is connected"
    )


@pytest.mark.asyncio
async def test_register_is_a_noop_when_vector_is_disabled() -> None:
    provider = VectorProvider(config=VectorConfig(enabled=False))
    container = _FakeContainer()

    await provider.register(container)  # type: ignore[arg-type]

    assert DocumentVectorStoreProtocol not in container.singletons


@pytest.mark.asyncio
async def test_the_document_store_factory_bridges_to_the_infra_store() -> None:
    """The registered factory must produce the AI-layer adapter over the
    connected infra store — the bridge `create_vector_store` documents."""
    from quadkit.vector.adapters.vector_store import VectorStoreAdapter
    from quadkit.vector.backends.memory import MemoryVectorStore

    backend = MemoryVectorStore()
    provider = VectorProvider(config=VectorConfig(backend="memory"))
    provider._store = backend

    adapter = await provider._get_document_store()

    assert isinstance(adapter, VectorStoreAdapter)
    # Cached: one adapter shared by every AI consumer.
    assert await provider._get_document_store() is adapter
