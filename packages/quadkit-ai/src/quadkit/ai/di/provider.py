"""Intelligence Provider for Quadkit Framework dependency injection.

This module defines the main provider class that integrates Quadkit AI
with the Quadkit Framework's dependency injection system.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from quadkit.ai.config import AIConfig, get_subsystem_config
from quadkit.contracts import (
    CacheBackendProtocol,
    HealthCheckResult,
    HealthStatus,
    ProviderPriority,
)
from quadkit.contracts.ai import AIProviderProtocol
from quadkit.contracts.core.di import (
    ContainerRegistrarProtocol,
    ContainerResolverProtocol,
)
from quadkit.contracts.data import DatabaseProviderProtocol
from quadkit.di.provider import Provider
from quadkit.logging import get_logger, safe_error_type

if TYPE_CHECKING:
    from quadkit.ai.llm.config import ClientConfig
    from quadkit.vector.config import VectorConfig

logger = get_logger(__name__)


class AIProvider(Provider, AIProviderProtocol):
    """Provider for registering Intelligence services with Quadkit DI container.

    This provider orchestrates sub-providers (LLMProvider, VectorProvider,
    RAGProvider, plus any subsystem discovered via the
    ``quadkit.ai.subsystems`` entry-point group) and is responsible for
    monitoring, governance, and AIProvider-specific services (RAGCache).

    Lifecycle: ``register()`` wires the explicit subsystems (llm, vector,
    rag) with config injection and discovers the remaining subsystems via
    entry points; ``boot()`` resolves the optional database/cache
    dependencies, initialises the RAG cache, and propagates ``boot()`` to
    every sub-provider; ``shutdown()`` tears them all down in reverse order.

    Example:
        >>> from quadkit.app import Application
        >>> from quadkit.ai import AIModule
        >>>
        >>> app = Application()
        >>> app.add_module(AIModule.configure(...))
        >>>
        >>> # LLMClientProtocol is now available for injection
        >>> @Controller("/chat")
        >>> class ChatController:
        ...     def __init__(self, llm: LLMClientProtocol):
        ...         self.llm = llm
    """

    name = "ai"
    priority = ProviderPriority.DOMAIN
    config_key: str | None = "ai"
    config_model: type | None = AIConfig
    optional_dependencies: tuple[str, ...] = ("db", "cache")

    def __init__(
        self,
        config: AIConfig | None = None,
        llm_config: ClientConfig | None = None,
        vector_config: VectorConfig | None = None,
        name: str = "ai",
    ) -> None:
        """Initialize the Intelligence Provider.

        Args:
            config: Initial AI configuration (optional; can be set by orchestrator)
            llm_config: LLM-specific configuration (overrides config.llm)
            vector_config: Vector-specific configuration (overrides config.vector)
            name: Provider name
        """
        super().__init__(name=name)
        self._config_override = config

        # Configuration overrides
        self._llm_config_override = llm_config
        self._vector_config_override = vector_config

        # Sub-provider references — populated in register()
        self._llm_sub: Any | None = None  # LLMProvider
        self._vector_sub: Any | None = None  # VectorProvider
        self._rag_sub: Any | None = None  # RAGProvider
        # Entry-point-discovered subsystem providers — tracked so boot() and
        # shutdown() can propagate their lifecycle (register() populates).
        self._discovered_providers: list[Any] = []

        # AIProvider-specific instances — populated in boot()
        self._rag_cache: Any | None = None
        self._metrics: Any | None = None
        self._governance: Any | None = None

        # Resolved optional dependencies
        self._database_provider: DatabaseProviderProtocol | None = None
        self._cache_backend: CacheBackendProtocol | None = None

    @property
    def intelligence_config(self) -> AIConfig:
        """Get the effective AI configuration.

        Precedence: constructor-provided config
        (``AIProvider(config=...)``), then orchestrator-injected YAML/env
        config (``provider.config``), then a default :class:`AIConfig`.
        The ``llm_config`` / ``vector_config`` constructor overrides are
        applied to the resolved config.
        """
        cfg = self._config_override or self.config or AIConfig()
        if self._llm_config_override:
            cfg.llm = self._llm_config_override
        if self._vector_config_override:
            cfg.vector = self._vector_config_override
        return cfg

    @property
    def database_provider(self) -> DatabaseProviderProtocol | None:
        """Get the resolved database provider (set during boot)."""
        return self._database_provider

    @property
    def cache_backend(self) -> CacheBackendProtocol | None:
        """Get the resolved cache backend (set during boot)."""
        return self._cache_backend

    async def register(self, container: ContainerRegistrarProtocol) -> None:
        """Register services with the DI container.

        Registers monitoring and config singletons directly; governance is
        registered by the GovernanceProvider discovered via the
        "quadkit.ai.subsystems" entry point. Delegates LLM, Vector, and
        RAG service registration to the respective sub-providers.

        Args:
            container: The Quadkit DI container
        """
        logger.info("Registering Quadkit AI services with container")

        # Resolve AIConfig — constructor-provided config takes precedence
        # over orchestrator-injected YAML/env config; llm/vector
        # constructor overrides are already applied (see the
        # ``intelligence_config`` property).
        intelligence_config = self.intelligence_config

        # Register config first so sub-services can inject it
        container.singleton(AIConfig, lambda: intelligence_config)

        # Monitoring is not registered here: the observability distribution
        # is held back from PyPI (plan 05 §8) and must leave no static
        # reference in this file. Its ObservabilityProvider arrives via the
        # "quadkit.ai.subsystems" entry point below whenever the package is
        # installed — the workspace always has it, a public install skips
        # the missing entry point and boots config-only.

        # LLM — delegate to LLMProvider
        if intelligence_config.llm:
            from quadkit.ai.llm.di.provider import LLMProvider

            self._llm_sub = LLMProvider(
                intelligence_config.llm,
                cache_backend=self._cache_backend,
            )
            await self._llm_sub.register(container)

        # Vector — delegate to VectorProvider
        if intelligence_config.vector:
            from quadkit.vector.di.provider import VectorProvider

            self._vector_sub = VectorProvider(intelligence_config.vector)
            await self._vector_sub.register(container)

        # RAG — delegate to RAGProvider
        if intelligence_config.rag:
            from quadkit.ai.rag.di.provider import RAGProvider

            self._rag_sub = RAGProvider(intelligence_config.rag)
            await self._rag_sub.register(container)

        # RAG cache — AIProvider-specific (wraps injected CacheBackendProtocol)
        if self._cache_backend:
            from quadkit.ai.rag.cache.manager import RAGCache

            container.singleton(RAGCache, lambda: self._rag_cache)
            container.singleton("rag_cache", lambda: self._rag_cache)

        # ------------------------------------------------------------------
        # Entry-point discovery for additional AI sub-packages.
        # Packages that declare the "quadkit.ai.subsystems" entry-point
        # group are loaded here without any hardcoded imports.
        # The three core subsystems (llm, vector, rag) are intentionally
        # skipped as they are wired above with explicit config injection.
        # ------------------------------------------------------------------
        _EXPLICIT_SUBSYSTEMS = frozenset({"llm", "vector", "rag"})
        try:
            from importlib.metadata import entry_points as _entry_points

            for _ep in _entry_points(group="quadkit.ai.subsystems"):
                if _ep.name in _EXPLICIT_SUBSYSTEMS:
                    continue
                # Config resolution: known top-level AIConfig fields first
                # (governance, observability), then the dynamic
                # ``AIConfig.subsystems[name]`` dict for third-party
                # subsystems — as documented in the package architecture.
                config_arg = get_subsystem_config(intelligence_config, _ep.name)
                try:
                    _provider_cls = _ep.load()
                except ImportError:
                    # Optional subsystem with unmet dependencies — degrade
                    # gracefully instead of aborting discovery of the rest.
                    logger.warning(
                        "AI subsystem entry point unavailable; skipping",
                        subsystem=_ep.name,
                        entry_point=_ep.value,
                    )
                    continue
                _sub_provider = (
                    _provider_cls(config=config_arg)
                    if config_arg is not None
                    else _provider_cls()
                )
                await _sub_provider.register(container)
                self._discovered_providers.append(_sub_provider)
                logger.info(
                    "Registered AI subsystem via entry-point",
                    subsystem=_ep.name,
                    provider=_ep.value,
                )
        except ImportError:
            logger.debug(
                "importlib.metadata unavailable; skipping AI subsystem discovery"
            )

        logger.info("Quadkit AI services registered successfully")

    async def chat(
        self,
        messages: list[Any],
        tools: list[Any] | None = None,
        **kwargs: Any,
    ) -> Any:
        """Chat with optional tool calling. Delegates to LLM sub-provider's client."""
        client = self._llm_sub.llm_client if self._llm_sub is not None else None
        if client is None:
            raise RuntimeError("LLM client not configured. Cannot perform chat.")
        return await client.complete(messages, tools=tools, **kwargs)

    async def boot(self, container: ContainerResolverProtocol) -> None:
        """Start the intelligence provider and propagate boot to sub-providers.

        Resolves AIProvider-specific optional dependencies (database, cache),
        initializes RAGCache, then propagates ``boot()`` to every sub-provider
        in wiring order: explicit subsystems (llm, vector, rag) first, then
        the entry-point-discovered subsystems — the latter resolve their own
        dependencies (LLM client, governance, memory, ...) from the container
        during boot.

        Args:
            container: The DI container
        """
        logger.info("Starting Quadkit AI provider")

        # Resolve optional dependencies from container.  resolve_optional is
        # the framework idiom for optional lookups: a real container raises
        # UnresolvableDependencyError (not ValueError/KeyError/TypeError) for
        # missing bindings, which a bare resolve + except would not swallow.
        self._database_provider = await container.resolve_optional(
            DatabaseProviderProtocol
        )
        if self._database_provider is None:
            logger.debug(
                "DatabaseProviderProtocol not available; governance persistence disabled"
            )

        self._cache_backend = await container.resolve_optional(CacheBackendProtocol)
        if self._cache_backend is None:
            logger.debug(
                "CacheBackendProtocol not available; RAG cache and governance caching disabled"
            )

        # RAG cache (wraps platform CacheBackendProtocol)
        if self._cache_backend:
            from quadkit.ai.rag.cache.manager import RAGCache

            self._rag_cache = RAGCache(backend=self._cache_backend)
            logger.info("Initialized RAGCache")

        # Propagate boot to every sub-provider, in wiring order: explicit
        # subsystems (llm, vector, rag) first, then entry-point-discovered
        # subsystems (which resolve their own dependencies from the container
        # during boot, e.g. the agent executor, governance persistence, ...).
        # A failing sub-provider means a misconfigured subsystem — let it
        # propagate so the application fails loudly instead of running
        # half-wired.
        for _sub in (
            self._llm_sub,
            self._vector_sub,
            self._rag_sub,
            *self._discovered_providers,
        ):
            if _sub is not None:
                await _sub.boot(container)

        logger.info("Quadkit AI provider started successfully")

    async def shutdown(self) -> None:
        """Clean up resources on application shutdown.

        Shuts down every sub-provider (explicit and entry-point-discovered)
        in reverse boot order. A failing sub-provider is logged and skipped
        so one broken subsystem cannot prevent the rest from tearing down.
        """
        logger.info("Shutting down Quadkit AI provider")

        # Shutdown sub-providers (reverse wiring order)
        subs = [
            sub
            for sub in (
                *reversed(self._discovered_providers),
                self._rag_sub,
                self._vector_sub,
                self._llm_sub,
            )
            if sub is not None
        ]
        for sub in subs:
            try:
                await sub.shutdown()
            except Exception as exc:  # noqa: BLE001 — best-effort shutdown; a failing sub-provider must not block the rest
                logger.warning(
                    "ai_sub_provider_shutdown_failed",
                    error_type=safe_error_type(exc),
                )

        # Clear all references
        self._llm_sub = None
        self._vector_sub = None
        self._rag_sub = None
        self._rag_cache = None
        self._discovered_providers = []

        logger.info("Quadkit AI provider shutdown complete")

    async def health_check(self, timeout: float = 5.0) -> HealthCheckResult:
        """Check provider health by aggregating sub-provider and local service checks.

        Returns:
            Structured HealthCheckResult with component health information
        """
        import time

        start_time = time.perf_counter()
        details: dict[str, Any] = {"components": {}}
        overall_status = HealthStatus.HEALTHY
        errors = []

        # LLM health — delegate to sub-provider
        if self._llm_sub is not None:
            cl_start = time.perf_counter()
            try:
                cl_health = await self._llm_sub.health_check(timeout=timeout)
                if isinstance(cl_health, dict):
                    details["components"]["llm"] = cl_health
                    if cl_health.get("status") not in ("healthy", None):
                        overall_status = HealthStatus.DEGRADED
                elif hasattr(cl_health, "model_dump"):
                    details["components"]["llm"] = cl_health.model_dump()
                    if (
                        hasattr(cl_health, "status")
                        and cl_health.status != HealthStatus.HEALTHY
                    ):
                        overall_status = HealthStatus.DEGRADED
                else:
                    details["components"]["llm"] = {"status": "healthy"}
            except Exception as exc:  # noqa: BLE001 — degrade without exposing provider details
                error_type = safe_error_type(exc)
                logger.error("llm_health_check_failed", error_type=error_type)
                details["components"]["llm"] = {
                    "status": "unhealthy",
                    "error_type": error_type,
                }
                overall_status = HealthStatus.DEGRADED
                errors.append(f"LLM health check failed ({error_type})")
            details["components"]["llm"]["latency_ms"] = (
                time.perf_counter() - cl_start
            ) * 1000

        # Vector health — delegate to sub-provider
        if self._vector_sub is not None:
            v_start = time.perf_counter()
            try:
                v_health = await self._vector_sub.health_check(timeout=timeout)
                if isinstance(v_health, HealthCheckResult):
                    details["components"]["vector"] = (
                        v_health.model_dump()
                        if hasattr(v_health, "model_dump")
                        else vars(v_health).copy()
                    )
                    if v_health.status != HealthStatus.HEALTHY:
                        overall_status = HealthStatus.DEGRADED
                elif isinstance(v_health, dict):
                    details["components"]["vector"] = v_health
                else:
                    details["components"]["vector"] = {"status": "healthy"}
            except Exception as exc:  # noqa: BLE001 — degrade without exposing provider details
                error_type = safe_error_type(exc)
                logger.error("vector_health_check_failed", error_type=error_type)
                details["components"]["vector"] = {
                    "status": "unhealthy",
                    "error_type": error_type,
                }
                overall_status = HealthStatus.DEGRADED
                errors.append(f"Vector health check failed ({error_type})")
            details["components"]["vector"]["latency_ms"] = (
                time.perf_counter() - v_start
            ) * 1000

        # RAG health — delegate to sub-provider
        if self._rag_sub is not None:
            r_start = time.perf_counter()
            try:
                r_health = await self._rag_sub.health_check(timeout=timeout)
                if isinstance(r_health, HealthCheckResult):
                    details["components"]["rag"] = (
                        r_health.model_dump()
                        if hasattr(r_health, "model_dump")
                        else vars(r_health).copy()
                    )
                    if r_health.status != HealthStatus.HEALTHY:
                        overall_status = HealthStatus.DEGRADED
                elif isinstance(r_health, dict):
                    details["components"]["rag"] = r_health
                else:
                    details["components"]["rag"] = {"status": "healthy"}
            except Exception as exc:  # noqa: BLE001 — degrade without exposing provider details
                error_type = safe_error_type(exc)
                logger.error("rag_health_check_failed", error_type=error_type)
                details["components"]["rag"] = {
                    "status": "unhealthy",
                    "error_type": error_type,
                }
                overall_status = HealthStatus.DEGRADED
                errors.append(f"RAG health check failed ({error_type})")
            details["components"]["rag"]["latency_ms"] = (
                time.perf_counter() - r_start
            ) * 1000

        return HealthCheckResult(
            component="ai",
            status=overall_status,
            details=details,
            error=" | ".join(errors) if errors else None,
            duration_ms=(time.perf_counter() - start_time) * 1000,
        )


__all__ = ["AIProvider"]
