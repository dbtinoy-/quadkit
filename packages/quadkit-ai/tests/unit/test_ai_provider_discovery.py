"""Tests for entry-point subsystem discovery in AIProvider.register().

Split from ``test_ai_provider.py`` (LOC ratchet). These tests use realistic
entry-point lists (including the llm/rag/vector core subsystems, exactly as
a full installation exposes them) instead of an empty list, so double
registration and lifecycle propagation are verified against the real
discovery path.
"""

from __future__ import annotations

import importlib
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from quadkit.ai.config import (
    AIConfig,
)
from quadkit.ai.config import (
    ClientConfig as LLMConfig,
)
from quadkit.ai.di.provider import AIProvider


class _FakeEntryPoint:
    """Minimal stand-in for ``importlib.metadata.EntryPoint``.

    ``load_error`` lets tests simulate an optional subsystem whose
    dependencies are not installed.
    """

    def __init__(self, name: str, value: str, cls: type | None = None,
                 load_error: Exception | None = None) -> None:
        self.name = name
        self.value = value
        self._cls = cls
        self._load_error = load_error

    def load(self) -> type:
        if self._load_error is not None:
            raise self._load_error
        assert self._cls is not None
        return self._cls


def _llm_entry_point() -> _FakeEntryPoint:
    """LLM entry point that loads the *real* (patchable) LLMProvider class."""
    return _FakeEntryPoint(
        "llm",
        "quadkit.ai.llm.di.provider:LLMProvider",
        cls=importlib.import_module("quadkit.ai.llm.di.provider").LLMProvider,
    )


class TestAIProviderSubsystemDiscovery:
    """Tests for entry-point subsystem discovery in AIProvider.register().

    These tests use realistic entry-point lists (including the llm/rag/vector
    core subsystems, exactly as a full installation exposes them) instead of
    an empty list, so double registration and lifecycle propagation are
    verified against the real discovery path.
    """

    @pytest.fixture
    def mock_container(self):
        container = MagicMock()
        container.singleton = MagicMock()
        container.resolve = AsyncMock(return_value=None)
        container.resolve_optional = AsyncMock(return_value=None)
        container.has = MagicMock(return_value=False)
        return container

    @pytest.mark.asyncio
    async def test_explicit_subsystems_not_re_registered_via_entry_points(
        self, mock_container
    ):
        """A full entry-point list must not re-register llm/vector/rag.

        The explicit config-injection branches own these subsystems; the
        entry-point loop skips them (see the package architecture doc).
        """
        config = AIConfig(llm=LLMConfig(provider="openai", model="gpt-4"))
        provider = AIProvider(config=config)

        eps = [
            _llm_entry_point(),
            _FakeEntryPoint(
                "vector",
                "quadkit.vector.di.provider:VectorProvider",
                cls=importlib.import_module("quadkit.vector.di.provider").VectorProvider,
            ),
            _FakeEntryPoint(
                "rag",
                "quadkit.ai.rag.di.provider:RAGProvider",
                cls=importlib.import_module("quadkit.ai.rag.di.provider").RAGProvider,
            ),
        ]
        with (
            patch("importlib.metadata.entry_points", return_value=eps),
            patch("quadkit.ai.llm.di.provider.LLMProvider") as mock_llm,
        ):
            mock_llm.return_value.register = AsyncMock()
            await provider.register(mock_container)

        # Exactly one LLMProvider: the explicit one, not a second from discovery
        assert mock_llm.call_count == 1
        assert provider._llm_sub is not None
        assert provider._discovered_providers == []

    @pytest.mark.asyncio
    async def test_discovered_subsystems_registered_and_tracked(
        self, mock_container
    ):
        """Non-core subsystems are loaded, registered, and tracked for boot."""
        provider = AIProvider()

        agents_cls = MagicMock(name="AgentsProvider")
        agents_cls.return_value.register = AsyncMock()
        memory_cls = MagicMock(name="MemoryProvider")
        memory_cls.return_value.register = AsyncMock()
        eps = [
            _llm_entry_point(),  # must be skipped (explicit subsystem)
            _FakeEntryPoint("agents", "fake:AgentsProvider", cls=agents_cls),
            _FakeEntryPoint("memory", "fake:MemoryProvider", cls=memory_cls),
        ]
        with (
            patch("importlib.metadata.entry_points", return_value=eps),
            patch("quadkit.ai.llm.di.provider.LLMProvider") as mock_llm,
        ):
            mock_llm.return_value.register = AsyncMock()
            await provider.register(mock_container)

        # LLM not configured → explicit branch skipped, and discovery must
        # not register it either.
        assert mock_llm.call_count == 0
        assert provider._discovered_providers == [
            agents_cls.return_value, memory_cls.return_value
        ]
        agents_cls.return_value.register.assert_awaited_once()
        memory_cls.return_value.register.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_discovered_subsystem_load_failure_skips_gracefully(
        self, mock_container
    ):
        """An unloadable subsystem must not abort discovery of the rest."""
        provider = AIProvider()

        healthy_cls = MagicMock(name="HealthyProvider")
        healthy_cls.return_value.register = AsyncMock()
        eps = [
            _FakeEntryPoint(
                "broken",
                "fake:BrokenProvider",
                load_error=ImportError("missing optional dependency"),
            ),
            _FakeEntryPoint("healthy", "fake:HealthyProvider", cls=healthy_cls),
        ]
        with patch("importlib.metadata.entry_points", return_value=eps):
            await provider.register(mock_container)

        assert provider._discovered_providers == [healthy_cls.return_value]
        healthy_cls.return_value.register.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_boot_propagates_to_discovered_subsystems(self, mock_container):
        """boot() calls sub-provider boot() in wiring order."""
        provider = AIProvider()

        llm_sub = MagicMock(name="llm")
        llm_sub.boot = AsyncMock()
        discovered = [MagicMock(name="discovered-0"), MagicMock(name="discovered-1")]
        for sub in discovered:
            sub.boot = AsyncMock()
        provider._llm_sub = llm_sub
        provider._discovered_providers = discovered

        await provider.boot(mock_container)

        llm_sub.boot.assert_awaited_once_with(mock_container)
        for sub in discovered:
            sub.boot.assert_awaited_once_with(mock_container)

    @pytest.mark.asyncio
    async def test_shutdown_propagates_to_discovered_subsystems(self):
        """shutdown() tears down discovered subsystems (reverse order) too."""
        provider = AIProvider()

        llm_sub = MagicMock(name="llm")
        llm_sub.shutdown = AsyncMock()
        provider._llm_sub = llm_sub

        first = MagicMock(name="first")
        first.shutdown = AsyncMock()
        second = MagicMock(name="second")
        second.shutdown = AsyncMock()
        provider._discovered_providers = [first, second]

        await provider.shutdown()

        first.shutdown.assert_awaited_once()
        second.shutdown.assert_awaited_once()
        llm_sub.shutdown.assert_awaited_once()
        # Discovered providers are cleared on shutdown
        assert provider._discovered_providers == []
