"""MemoryModule — DI module for quadkit-ai-memory."""

from __future__ import annotations

from typing import TYPE_CHECKING

from quadkit.contracts.ai.memory import (
    EpisodicMemoryProtocol,
    MemoryConsolidatorProtocol,
    MemoryStoreProtocol,
    SemanticMemoryProtocol,
    WorkingMemoryProtocol,
)
from quadkit.di.module import DynamicModule, Module, module

if TYPE_CHECKING:
    from quadkit.ai.memory.config import MemoryConfig


@module
class MemoryModule(Module):
    """Three-tier AI memory: working, episodic, and semantic.

    Call :meth:`configure` to register :class:`~quadkit.ai.memory.di.provider.MemoryProvider`
    and expose all memory protocol contracts for injection.

    Usage::

        from quadkit.ai.memory.config import MemoryConfig
        from quadkit.ai.memory import MemoryModule

        @module(
            imports=[MemoryModule.configure(MemoryConfig(...))]
        )
        class AppModule(Module):
            pass
    """

    @classmethod
    def configure(
        cls,
        config: MemoryConfig | None = None,
        enable_consolidation: bool = True,
        *,
        store: MemoryStoreProtocol | None = None,
    ) -> DynamicModule:
        """Create a MemoryModule with explicit configuration.

        Args:
            config: :class:`~quadkit.ai.memory.config.MemoryConfig` or ``None``
                for defaults (in-memory backend, standard budget fractions).
            enable_consolidation: Register the
                :class:`~quadkit.ai.memory.consolidation.ConsolidationScheduler`
                which periodically promotes episodic memories into semantic
                storage. Defaults to ``True``.
            store: Host-owned backend for ``default_backend='custom'``. The host
                must initialize, authorize, monitor and close it separately.

        Returns:
            A :class:`~quadkit.di.module.DynamicModule` descriptor.
        """
        from quadkit.ai.memory.di.provider import MemoryProvider

        return DynamicModule(
            module=cls,
            providers=[
                MemoryProvider(
                    config=config,
                    enable_consolidation=enable_consolidation,
                    store=store,
                )
            ],
            exports=[
                MemoryStoreProtocol,
                EpisodicMemoryProtocol,
                SemanticMemoryProtocol,
                WorkingMemoryProtocol,
                MemoryConsolidatorProtocol,
            ],
            # Memory protocols are infrastructure contracts, not application
            # surfaces: `AgentsProvider.boot` resolves `WorkingMemoryProtocol`
            # with ``resolve_optional`` so the executor can assemble context,
            # and optional resolution still enforces module visibility. A
            # framework module cannot import this one (its ``imports=[...]``
            # belongs to the framework), so without global visibility every
            # agent would run with ``working_memory=None`` and no
            # conversation would be persisted no matter the configured
            # backend. Global visibility is what makes the memory module
            # usable at all; the ports stay narrow and owner-scoped.
            is_global=True,
        )

    @classmethod
    def stub(cls, config: MemoryConfig | None = None) -> DynamicModule:
        """Create a MemoryModule suitable for unit and integration testing.

        Uses the in-memory backend with minimal side effects. Consolidation
        scheduling is disabled by default to avoid background timer tasks.
        Non-in-memory configuration is rejected; use ``configure`` with an
        explicitly supplied store instead.

        Args:
            config: Optional :class:`~quadkit.ai.memory.config.MemoryConfig`
                override. Uses safe test defaults when ``None``.

        Returns:
            A :class:`~quadkit.di.module.DynamicModule` descriptor.
        """
        from quadkit.ai.memory.di.provider import MemoryProvider

        return DynamicModule(
            module=cls,
            providers=[MemoryProvider(config=config, enable_consolidation=False)],
            exports=[
                MemoryStoreProtocol,
                EpisodicMemoryProtocol,
                SemanticMemoryProtocol,
                WorkingMemoryProtocol,
                MemoryConsolidatorProtocol,
            ],
        )


__all__ = ["MemoryModule"]
