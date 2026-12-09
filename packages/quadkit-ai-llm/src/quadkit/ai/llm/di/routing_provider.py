"""LLM Routing Provider for Quadkit Framework dependency injection.

Registers the multi-provider LLMRouter and its dependencies
(quota backend, inference logger, and routing clients) with the
DI container so the router is injectable throughout the application.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from quadkit.contracts.ai.routing import (
    InferenceLoggerProtocol,
    LLMRouterProtocol,
    QuotaBackendProtocol,
)
from quadkit.contracts.core.health import HealthCheckResult, HealthStatus
from quadkit.di.decorators import inject
from quadkit.di.provider import Provider, ProviderPriority
from quadkit.logging import (
    get_logger,
)

if TYPE_CHECKING:
    from quadkit.ai.llm.selection.core import ModelSelector
    from quadkit.contracts.ai import LLMClientProtocol
    from quadkit.contracts.core.di import (
        ContainerRegistrarProtocol,
        ContainerResolverProtocol,
    )

from quadkit.ai.llm.routing import (
    DatabaseInferenceLogger,
    DatabaseQuotaBackend,
    InMemoryInferenceLogger,
    InMemoryQuotaBackend,
    LLMConfig,
    LLMRouter,
)
from quadkit.ai.llm.routing.di_factories import create_routing_clients
from quadkit.contracts.data import DatabaseProviderProtocol

logger = get_logger(__name__)

__all__ = ["LLMRoutingProvider"]


@inject
class LLMRoutingProvider(Provider):
    """Provider that registers the multi-provider LLM router with the DI container.

    Builds the :class:`~quadkit.ai.llm.routing.LLMRouter` from a
    :class:`~quadkit.ai.llm.routing.LLMConfig`, chooses the appropriate
    quota backend and inference logger, and registers everything as singletons.

    Configuration is explicit-only: ``LLMConfig`` is built from ``QK_AI_LLM__``
    environment variables via ``LLMConfig.from_env()`` and is not bound to a
    ``QuadkitConfig`` section, so this provider declares no ``config_key``/
    ``config_model`` attributes.

    Example:
        >>> from quadkit.ai.llm.module import LLMModule
        >>> from quadkit.ai.llm.routing import LLMConfig
        >>>
        >>> app.use(LLMModule.configure(routing=LLMConfig.from_env()))
        >>>
        >>> # LLMRouterProtocol is now injectable:
        >>> class MyService:
        ...     def __init__(self, router: LLMRouterProtocol) -> None:
        ...         self.router = router
    """

    name = "llm_routing"
    priority = ProviderPriority.DOMAIN

    def __init__(
        self,
        config: LLMConfig | None = None,
        database_provider: DatabaseProviderProtocol | None = None,
        model_selector: ModelSelector | None = None,
    ) -> None:
        """Initialise the LLM routing provider.

        Args:
            config: Routing configuration; defaults to ``LLMConfig.from_env()``.
            database_provider: Injected DB provider used when ``quota.backend``
                or ``logging.backend`` is ``database``.
            model_selector: Optional model selector for capability-based
                routing.  When provided, ``required_capabilities`` in route
                kwargs will filter providers whose models lack the requested
                capabilities.
        """
        super().__init__(name="llm_routing")
        self.config = config or LLMConfig.from_env()
        self.database_provider = database_provider
        self._model_selector = model_selector
        self._router: LLMRouter | None = None
        self._clients: dict[str, LLMClientProtocol] = {}

    def _build_quota_backend(
        self,
        db: DatabaseProviderProtocol | None,
    ) -> QuotaBackendProtocol:
        """Choose the quota backend for the given DB provider (None → memory)."""
        if self.config.quota.backend == "database" and db is not None:
            logger.info("llm.routing: using database quota backend")
            return DatabaseQuotaBackend(db=db)
        logger.info("llm.routing: using in-memory quota backend")
        return InMemoryQuotaBackend()

    def _build_inference_logger(
        self,
        db: DatabaseProviderProtocol | None,
    ) -> InferenceLoggerProtocol:
        """Choose the inference logger for the given DB provider (None → memory)."""
        if self.config.logging.backend == "database" and db is not None:
            logger.info("llm.routing: using database inference logger")
            return DatabaseInferenceLogger(
                db=db,
                store_content=self.config.logging.store_content,
            )
        logger.info("llm.routing: using in-memory inference logger")
        return InMemoryInferenceLogger(max_size=self.config.logging.max_entries)

    def _build_router(
        self,
        quota_backend: QuotaBackendProtocol,
        inference_logger: InferenceLoggerProtocol,
    ) -> LLMRouter:
        """Compose the router from the current clients and backends."""
        return LLMRouter(
            config=self.config,
            clients=self._clients,
            quota_backend=quota_backend,
            inference_logger=inference_logger,
            model_selector=self._model_selector,
        )

    async def register(self, container: ContainerRegistrarProtocol) -> None:
        """Build and register the LLMRouter with the DI container.

        Args:
            container: The Quadkit DI container registrar.
        """
        logger.info("llm.routing: registering multi-provider router")

        container.singleton(LLMConfig, self.config)
        self._clients = create_routing_clients(self.config)

        quota_backend = self._build_quota_backend(self.database_provider)
        inference_logger = self._build_inference_logger(self.database_provider)
        router = self._build_router(quota_backend, inference_logger)
        self._router = router

        container.singleton(QuotaBackendProtocol, lambda: quota_backend)
        container.singleton(LLMRouterProtocol, lambda: router)
        container.singleton("llm_router", lambda: router)
        container.singleton(InferenceLoggerProtocol, lambda: inference_logger)
        logger.info(
            "llm.routing: router registered with %d providers",
            len(self.config.providers),
        )

    async def boot(self, container: ContainerResolverProtocol) -> None:
        """Upgrade to database backends once the DB provider is resolvable.

        ``register()`` runs before the database provider is instantiated, so a
        caller that asked for ``quota.backend`` / ``logging.backend ==
        "database"`` but did not hand this provider a ``DatabaseProviderProtocol``
        starts on in-memory backends. During boot — where resolution is allowed —
        resolve the DB provider and rebind the router so telemetry and quota
        persist. A missing provider is not fatal: the router keeps its in-memory
        backends.

        Args:
            container: The DI container resolver.
        """
        if self.database_provider is not None:
            return
        if (
            self.config.quota.backend != "database"
            and self.config.logging.backend != "database"
        ):
            return
        try:
            db = await container.resolve_optional(DatabaseProviderProtocol)
        except Exception as exc:  # noqa: BLE001 - optional telemetry must not fail boot
            logger.warning(
                "llm.routing: cannot resolve database provider; keeping in-memory backends",
                error_type=type(exc).__name__,
            )
            return
        if db is None:
            logger.warning(
                "llm.routing: database backend requested but no "
                "DatabaseProviderProtocol is registered; keeping in-memory backends",
            )
            return

        try:
            quota_backend = self._build_quota_backend(db)
            inference_logger = self._build_inference_logger(db)
            router = self._build_router(quota_backend, inference_logger)
            container.bind(cast("Any", QuotaBackendProtocol), quota_backend)
            container.bind(cast("Any", InferenceLoggerProtocol), inference_logger)
            container.bind(cast("Any", LLMRouterProtocol), router)
            cast("Any", container).bind("llm_router", router)
        except Exception as exc:  # noqa: BLE001 - keep the in-memory router on failure
            logger.warning(
                "llm.routing: failed to upgrade to database backends; keeping in-memory",
                error_type=type(exc).__name__,
            )
            return
        self.database_provider = db
        self._router = router
        logger.info("llm.routing: rebound to database quota + inference logger")

    async def shutdown(self) -> None:
        """Close all routing clients on application shutdown."""
        if self._router is not None:
            try:
                await self._router.close()
            except Exception as exc:  # noqa: BLE001 — routing provider shutdown is best-effort
                logger.warning(
                    "llm.routing: error during shutdown",
                    error_type=type(exc).__name__,
                )
            self._router = None
        logger.info("llm.routing: provider shutdown complete")

    async def health_check(self, timeout: float = 5.0) -> HealthCheckResult:
        """Return basic health information for the router.

        Args:
            timeout: Unused; retained for interface compatibility.

        Returns:
            A dict with ``status`` and ``providers`` keys.
        """
        providers = [p.name for p in self.config.providers]
        return HealthCheckResult(
            component="llm_routing",
            status=(
                HealthStatus.HEALTHY
                if self._router is not None
                else HealthStatus.DEGRADED
            ),
            details={"providers": providers},
        )
