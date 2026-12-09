"""DI provider for quadkit-ai-memory."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, cast

from quadkit.ai.memory.backends.in_memory import InMemoryMemoryBackend
from quadkit.ai.memory.config import MemoryConfig
from quadkit.ai.memory.consolidation.consolidator import MemoryConsolidator
from quadkit.ai.memory.consolidation.scheduler import ConsolidationScheduler
from quadkit.ai.memory.episodic.store import EpisodicMemoryStore
from quadkit.ai.memory.pruning.pruner import DynamicContextPruner
from quadkit.ai.memory.retrieval.ranking import RelevanceRanker
from quadkit.ai.memory.retrieval.retriever import MemoryRetriever
from quadkit.ai.memory.semantic.store import SemanticMemoryStore
from quadkit.ai.memory.working.manager import WorkingMemoryManager
from quadkit.contracts.ai.memory import (
    EpisodicMemoryProtocol,
    MemoryConsolidatorProtocol,
    MemoryStoreProtocol,
    SemanticMemoryProtocol,
    WorkingMemoryProtocol,
)
from quadkit.contracts.core.health import HealthCheckResult, HealthStatus
from quadkit.di.provider import Provider, ProviderPriority
from quadkit.logging import (
    get_logger,
)

if TYPE_CHECKING:
    from quadkit.contracts.core.di import (
        ContainerRegistrarProtocol,
        ContainerResolverProtocol,
    )

logger = get_logger(__name__)


class MemoryProvider(Provider):
    """Registers all memory services in the DI container.

    Wires up the MemoryStoreProtocol, EpisodicMemoryProtocol,
    SemanticMemoryProtocol, WorkingMemoryProtocol, and consolidation
    services. The default backend is ``InMemoryMemoryBackend``. For another
    backend, configure ``default_backend='custom'`` and supply the store
    explicitly; its lifecycle and security remain the host's responsibility.

    Note:
        Entries carry an ``owner_id``, but the selected backend and host
        determine isolation. In particular, shared vector backends do not
        enforce an owner predicate on all writes/deletes, and cache operations
        are not an atomic tenant-security boundary.
    """

    name = "ai-memory"
    priority = ProviderPriority.DOMAIN
    config_key: str | None = "ai_memory"
    config_model: type | None = MemoryConfig

    def __init__(
        self,
        config: MemoryConfig | None = None,
        enable_consolidation: bool = True,
        *,
        store: MemoryStoreProtocol | None = None,
    ) -> None:
        """Initialise the provider.

        Args:
            config: Memory configuration. Defaults to ``MemoryConfig()``.
            enable_consolidation: Start the consolidation scheduler during
                :meth:`boot`. When ``False``, the scheduler is never started
                regardless of ``config.consolidation.enabled``.
            store: Host-owned store, required for ``default_backend='custom'``.
        """
        super().__init__()
        self._requested_config = config
        self._mem_config = config or MemoryConfig()
        self._enable_consolidation = enable_consolidation
        self._requested_store = store
        self._active_store: MemoryStoreProtocol | None = None
        self._scheduler: ConsolidationScheduler | None = None

    async def register(self, container: ContainerRegistrarProtocol) -> None:
        """Register memory services.

        Args:
            container: DI container registrar.
        """
        self._mem_config = self._requested_config or (
            self.config
            if isinstance(getattr(self, "config", None), MemoryConfig)
            else self._mem_config
        )
        self._active_store = None
        if not self._mem_config.enabled:
            container.singleton(MemoryConfig, self._mem_config)
            logger.info("memory_disabled", reason="MemoryConfig.enabled=False")
            return

        if self._mem_config.default_backend == "in_memory":
            if self._requested_store is not None:
                raise ValueError("Memory store requires custom backend configuration")
            backend: MemoryStoreProtocol = InMemoryMemoryBackend(
                ttl_seconds=self._mem_config.ttl_seconds
            )
        elif self._mem_config.default_backend == "custom":
            candidate = self._requested_store
            if candidate is None or not all(
                callable(getattr(candidate, name, None))
                for name in (
                    "store",
                    "retrieve",
                    "get_recent",
                    "delete",
                    "clear",
                    "health_check",
                )
            ):
                raise ValueError(
                    "Custom memory backend requires a valid explicit store"
                )
            backend = candidate
        else:
            raise ValueError(
                "Unsupported memory backend; use in_memory or an explicitly supplied custom store"
            )

        container.singleton(MemoryConfig, self._mem_config)
        episodic = EpisodicMemoryStore(backend=backend)
        semantic = SemanticMemoryStore(
            min_confidence=self._mem_config.semantic.min_confidence,
            max_facts_per_entity=self._mem_config.semantic.max_facts_per_entity,
        )
        working = WorkingMemoryManager(
            episodic=episodic,
            semantic=cast("SemanticMemoryProtocol", semantic),
            config=self._mem_config.working,
        )
        consolidator = MemoryConsolidator(config=self._mem_config.consolidation)
        retriever = MemoryRetriever(sources=[backend])

        container.singleton(MemoryStoreProtocol, lambda: backend)
        container.singleton(EpisodicMemoryProtocol, lambda: episodic)
        container.singleton(SemanticMemoryProtocol, lambda: semantic)
        container.singleton(WorkingMemoryProtocol, lambda: working)
        container.singleton(MemoryConsolidatorProtocol, lambda: consolidator)
        container.singleton(MemoryRetriever, lambda: retriever)
        container.singleton(RelevanceRanker, RelevanceRanker)
        # Register pruner — the container will auto-inject TokenCounterProtocol
        container.singleton(DynamicContextPruner, DynamicContextPruner)

        self._active_store = backend
        logger.debug("memory_services_registered")

    async def boot(self, container: ContainerResolverProtocol) -> None:
        """Start the consolidation scheduler if enabled.

        Args:
            container: Resolved DI container.
        """
        if not self._mem_config.enabled:
            return

        if self._enable_consolidation and self._mem_config.consolidation.enabled:
            store = self._active_store
            consolidator = await container.resolve_optional(MemoryConsolidatorProtocol)
            if store is None or consolidator is None:
                logger.warning("memory_consolidation_dependencies_missing")
                return

            self._scheduler = ConsolidationScheduler(
                store=store,
                consolidator=consolidator,
                config=self._mem_config.consolidation,
            )
            await self._scheduler.start()
            logger.info("memory_consolidation_scheduler_started")

    async def shutdown(self) -> None:
        """Stop the consolidation scheduler."""
        try:
            if self._scheduler:
                await self._scheduler.stop()
                self._scheduler = None
        finally:
            # The injected store is host-owned; do not close it here.
            self._active_store = None

    async def health_check(self, timeout: float = 5.0) -> HealthCheckResult:
        """Probe the selected store without exposing backend error details."""
        if self._active_store is None:
            return HealthCheckResult(component=self.name, status=HealthStatus.UNKNOWN)
        try:
            result = await asyncio.wait_for(
                self._active_store.health_check(timeout=timeout), timeout=timeout
            )
            status = (
                result.status
                if isinstance(result, HealthCheckResult)
                and isinstance(result.status, HealthStatus)
                else HealthStatus.UNHEALTHY
            )
        except Exception:  # noqa: BLE001 -- report unhealthy without provider details
            status = HealthStatus.UNHEALTHY
        return HealthCheckResult(component=self.name, status=status)


__all__ = ["MemoryProvider"]
