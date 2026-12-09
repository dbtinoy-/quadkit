"""DI provider for quadkit-vector."""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any, cast

from quadkit.contracts.ai.vector import DocumentVectorStoreProtocol
from quadkit.contracts.core import HealthCheckResult, HealthStatus, ProviderPriority
from quadkit.contracts.data.vector.protocols import (
    VectorCollectionProtocol,
    VectorStoreProtocol,
)
from quadkit.di.provider import Provider
from quadkit.logging import get_logger
from quadkit.vector.backends.registry import VectorStoreRegistry
from quadkit.vector.config import VectorConfig
from quadkit.vector.constants import (
    BACKEND_PGVECTOR,
)

if TYPE_CHECKING:
    from quadkit.contracts.core.di import (
        ContainerRegistrarProtocol,
        ContainerResolverProtocol,
    )

logger = get_logger(__name__)


class VectorProvider(Provider):
    """Register vector store services into the DI container.

    Selects the backend based on ``VectorConfig.backend`` and registers
    the appropriate ``VectorStoreProtocol`` implementation.

    Supports single-backend and multi-backend (``VectorConfig.backends``)
    modes.  In multi-backend mode each entry is registered under its name
    via ``container.singleton(..., name=entry.name)``.  The primary backend
    (``primary=True`` or the first entry) also receives the unnamed
    binding for backward compatibility.
    """

    name = "vector"
    priority = ProviderPriority.INFRASTRUCTURE
    config_key: str | None = "vector"
    config_model: type | None = VectorConfig

    def __init__(self, config: VectorConfig | None = None) -> None:
        """Initialize with optional config.

        Args:
            config: Optional :class:`~quadkit.vector.config.VectorConfig`.
                When ``None``, the orchestrator injects the typed ``vector``
                yaml section after construction (``config_key``) and before
                :meth:`register`; framework defaults apply if no section exists.
        """
        super().__init__()
        self._requested_config = config
        # Keep ``None`` when constructed without a config so the orchestrator
        # can late-inject the yaml section into provider.config; register()
        # resolves the effective config (explicit → injected → default).
        self._config = config
        self._store: VectorStoreProtocol | None = None
        #: Cached AI-layer adapter (see ``_get_document_store``).
        self._document_store: Any | None = None
        # Multi-backend: (name, store) pairs; populated by _register_multi_backend
        # and potentially updated during boot() for pgvector entries.
        self._store_services: list[tuple[str, Any]] = []

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _get_store(self) -> VectorStoreProtocol:
        """Return the single-backend store, raising if boot() has not run yet."""
        if self._store is None:
            raise RuntimeError(
                "VectorStoreProtocol resolved before VectorProvider.boot() completed. "
                "Ensure the application fully boots before resolving vector services."
            )
        return self._store

    def _create_store(self, config: VectorConfig) -> Any:
        """Instantiate (but do not connect) the store for *config*.

        Returns ``None`` for the pgvector backend because
        :class:`~quadkit.vector.backends.pgvector.PgVectorStore` requires a
        ``DatabaseProviderProtocol`` that can only be resolved from the DI
        container during :meth:`boot`.  All other backends are created eagerly
        at registration time.
        """
        registry = VectorStoreRegistry.with_defaults()
        return registry.create_store(config.backend, config)

    async def _maybe_wrap_with_tenancy(
        self,
        store: VectorStoreProtocol,
        container: ContainerResolverProtocol,
    ) -> VectorStoreProtocol:
        """Wrap *store* with ``TenantVectorStoreDecorator`` when tenancy is enabled."""
        if not self._config.tenancy.enabled:
            return store

        from quadkit.primitives.context import Context
        from quadkit.vector.tenancy.decorator import TenantVectorStoreDecorator
        from quadkit.vector.tenancy.resolver import (
            TemplatedTenantCollectionResolver,
        )

        ctx = await container.resolve(Context)
        kind = self._config.tenancy.resolver_kind
        if kind == "pinecone_namespace":
            from quadkit.vector.tenancy.pinecone_namespace import (
                PineconeNamespaceTenantResolver,
            )

            resolver: Any = PineconeNamespaceTenantResolver()
        else:
            resolver = TemplatedTenantCollectionResolver()

        return TenantVectorStoreDecorator(inner=store, resolver=resolver, ctx=ctx)

    def _make_named_store_factory(self, name: str) -> Any:
        """Return a factory closure that reads the named store from ``_store_services``.

        The closure defers resolution until the singleton is actually requested,
        which means pgvector stores (created in boot()) are safely accessible
        after the provider has fully booted.
        """

        def _factory() -> VectorStoreProtocol:
            for n, s in self._store_services:
                if n == name:
                    store: VectorStoreProtocol | None = s
                    if store is None:
                        raise RuntimeError(
                            f"Vector store '{name}' is not yet initialized. "
                            "Ensure VectorProvider.boot() has completed before "
                            "resolving named vector stores."
                        )
                    return store
            raise RuntimeError(f"Named vector store '{name}' not found in provider.")

        return _factory

    # ------------------------------------------------------------------
    # Provider lifecycle
    # ------------------------------------------------------------------

    async def register(
        self,
        container: ContainerRegistrarProtocol,
    ) -> None:
        """Register the vector store config and (lazy) singleton bindings.

        Late config binding: when constructed with no explicit config, the
        orchestrator injects the typed ``vector`` yaml section before this
        call; the effective config resolves as explicit → injected → default
        so the automatic path behaves identically to the explicit one.
        """
        self._config = (
            self._requested_config
            or (
                self.config
                if isinstance(getattr(self, "config", None), VectorConfig)
                else None
            )
            or VectorConfig()
        )
        container.singleton(VectorConfig, self._config)

        if not self._config.enabled:
            logger.info("vector_disabled", reason="VectorConfig.enabled=False")
            return

        # Unnamed binding — will be overwritten by the primary in multi-backend mode.
        container.singleton(VectorStoreProtocol, factory=self._get_store)

        # VectorModule.configure()/.stub() also declares
        # VectorCollectionProtocol in its exports=[...] list (the
        # collection-scoped handle returned by
        # VectorStoreProtocol.get_collection()), but until this binding
        # existed nothing ever registered a container key for it — only
        # VectorStoreProtocol was bound. Bind the configured default
        # collection (VectorConfig.collection_name) via a lazy factory so
        # callers that depend on the exported VectorCollectionProtocol (per
        # the module's own documented contract) can resolve it directly.
        # The factory defers to self._get_store(), which raises until
        # boot() connects the store, so this is safe to register now.
        # Resolution still raises CollectionNotFoundError if the collection
        # has not been created yet — the same error an app would get
        # calling get_collection() itself — since the store can't know a
        # dimension/metric to create one on demand.
        container.singleton(
            VectorCollectionProtocol,
            factory=self._resolve_default_collection,
        )
        # The AI layer (`quadkit-ai-rag` retrieval, `quadkit-ai-memory`'s
        # vector backend, agent retrieval tools) speaks
        # ``DocumentVectorStoreProtocol``, not the infra protocol above.
        # `create_vector_store` is the documented bridge between them and had
        # no registration anywhere, so a generated app could connect a real
        # vector backend and still have every AI-layer consumer resolve
        # nothing. Registered as a lazy factory: boot() fills in the store.
        container.singleton(
            DocumentVectorStoreProtocol,
            factory=self._get_document_store,
        )

        if self._config and self._config.backends:
            self._register_multi_backend(container)
        else:
            logger.info("vector_provider_registered", backend=self._config.backend)

    async def _resolve_default_collection(
        self, _resolver: Any = None
    ) -> VectorCollectionProtocol:
        """Lazily resolve the configured default collection from the store."""
        store = self._get_store()
        return await store.get_collection(self._config.collection_name)

    def _register_multi_backend(
        self,
        container: ContainerRegistrarProtocol,
    ) -> None:
        """Register multiple named vector backends.

        Each backend receives a named DI binding resolvable via
        ``Annotated[VectorStoreProtocol, Named(entry.name)]`` (or
        ``container.resolve(..., name=entry.name)``).  The primary backend
        (``primary=True`` or the first entry by identity) also receives the
        unnamed ``VectorStoreProtocol`` binding for backward compatibility.
        """
        for entry in self._config.backends:
            synthetic_config = VectorConfig.from_named(entry, base=self._config)
            store = self._create_store(synthetic_config)  # None for pgvector
            self._store_services.append((entry.name, store))

            # Use direct reference capture for non-pgvector stores (canonical pattern).
            # pgvector stores are None here and filled in during boot(), so they need
            # the deferred closure that searches _store_services at resolution time.
            factory = (
                self._make_named_store_factory(entry.name)
                if store is None
                else lambda s=store: s
            )

            # Named binding — resolvable via Annotated[VectorStoreProtocol, Named(name)]
            container.singleton(VectorStoreProtocol, factory=factory, name=entry.name)

            # Unnamed binding for the primary backend (backward compat)
            if entry.primary or self._config.backends[0] is entry:
                container.singleton(VectorStoreProtocol, factory=factory)

        logger.info(
            "vector_provider_registered",
            backend="multi",
            count=len(self._config.backends),
        )

    async def _get_document_store(self) -> Any:
        """The AI-layer adapter over the connected infra store.

        Built once, on first resolution (after boot has connected the infra
        store), and cached so every AI consumer shares one adapter and one
        embedding cache.
        """
        if self._document_store is None:
            from quadkit.vector.di.factories import create_vector_store

            self._document_store = await create_vector_store(
                self._config,
                infra_store=cast("Any", self._store),
            )
        return self._document_store

    async def boot(
        self,
        container: ContainerResolverProtocol,
    ) -> None:
        """Connect to the vector store(s).

        Multi-backend mode:
            All stores are connected in parallel via ``asyncio.gather``.
            pgvector entries whose store could not be created at register time
            are instantiated here using the fully-resolved DI container.
            On partial failure the successfully-connected stores are
            disconnected before re-raising the first error.

        Single-backend mode:
            Preserves the original sequential boot behaviour.
        """
        if not self._config.enabled:
            return

        if self._store_services:
            await self._boot_multi_backend(container)
            return

        # ---- single-backend path (original behaviour) ----
        backend = self._config.backend

        if backend == BACKEND_PGVECTOR:
            from typing import Annotated

            from quadkit.contracts.data.sql.database import DatabaseProviderProtocol
            from quadkit.di.markers import Named
            from quadkit.vector.backends.pgvector import PgVectorStore

            db_name = self._config.pgvector.database
            db = await container.resolve(
                Annotated[DatabaseProviderProtocol, Named(db_name)]
            )
            self._store = PgVectorStore(provider=db, config=self._config.pgvector)
        else:
            self._store = self._create_store(self._config)

        await self._store.connect()
        self._store = await self._maybe_wrap_with_tenancy(self._store, container)
        container.bind(cast("Any", VectorStoreProtocol), self._store)
        logger.info("vector_store_connected", backend=backend)

    async def _boot_multi_backend(
        self,
        container: ContainerResolverProtocol,
    ) -> None:
        """Resolve pgvector placeholders and connect all stores in parallel."""
        # Fill in pgvector entries that returned None from _create_store.
        for i, (name, store) in enumerate(self._store_services):
            if store is not None:
                continue

            # Locate the original NamedVectorConfig entry by name.
            entry = next(e for e in self._config.backends if e.name == name)
            synthetic_config = VectorConfig.from_named(entry, base=self._config)

            from typing import Annotated

            from quadkit.contracts.data.sql.database import DatabaseProviderProtocol
            from quadkit.di.markers import Named
            from quadkit.vector.backends.pgvector import PgVectorStore

            db_name = synthetic_config.pgvector.database
            db = await container.resolve(
                Annotated[DatabaseProviderProtocol, Named(db_name)]
            )
            pgvector_store = PgVectorStore(
                provider=db, config=synthetic_config.pgvector
            )
            self._store_services[i] = (name, pgvector_store)

        # Connect all stores in parallel; handle partial failures gracefully.
        results = await asyncio.gather(
            *(svc.connect() for _, svc in self._store_services),
            return_exceptions=True,
        )
        errors = [r for r in results if isinstance(r, BaseException)]
        if errors:
            # Disconnect already-connected stores before propagating the error.
            for (_, svc), result in zip(self._store_services, results, strict=False):
                if not isinstance(result, BaseException):
                    try:
                        await svc.disconnect()
                    except Exception as e:  # noqa: BLE001 — best-effort cleanup; all stores must attempt disconnect
                        logger.warning(
                            "vector_store_disconnect_failed_on_cleanup",
                            error_type=type(e).__name__,
                        )
            raise errors[0]

        # Wrap each store with tenancy if enabled, then re-bind in container.
        for i, (name, svc) in enumerate(self._store_services):
            wrapped = await self._maybe_wrap_with_tenancy(svc, container)
            self._store_services[i] = (name, wrapped)

        logger.info("vector_stores_connected", count=len(self._store_services))

    async def shutdown(self) -> None:
        """Disconnect from all vector store(s).

        Multi-backend mode: stores are disconnected in LIFO order; errors
        are suppressed so all stores get a chance to clean up.

        Single-backend mode: original behaviour is preserved.
        """
        if self._store_services:
            for _, svc in reversed(self._store_services):
                try:
                    await svc.disconnect()
                except Exception as e:  # noqa: BLE001 — best-effort shutdown; all stores must attempt disconnect
                    logger.warning(
                        "vector_store_disconnect_failed", error_type=type(e).__name__
                    )
            logger.info("vector_stores_disconnected", count=len(self._store_services))
            return

        if self._store is not None:
            await self._store.disconnect()
            logger.info("vector_store_disconnected")
            self._store = None

    async def health_check(self, timeout: float = 5.0) -> HealthCheckResult:
        """Check provider health across all registered backends.

        Multi-backend mode: health checks run in parallel; the overall
        status is the worst individual status
        (UNHEALTHY > DEGRADED > HEALTHY).

        Single-backend mode: original behaviour is preserved.

        Args:
            timeout: Maximum seconds to wait for each health check response.

        Returns:
            :class:`~quadkit.contracts.core.HealthCheckResult` with status
            and per-backend component details.
        """
        start = time.perf_counter()

        if not self._config.enabled:
            return HealthCheckResult(
                component="vector",
                status=HealthStatus.DEGRADED,
                message="vector not enabled",
                duration_ms=(time.perf_counter() - start) * 1000,
            )

        if self._store_services:
            results = await asyncio.gather(
                *(svc.health_check(timeout=timeout) for _, svc in self._store_services),
                return_exceptions=True,
            )
            statuses: list[HealthStatus] = []
            details: dict[str, str] = {}
            for (name, _), result in zip(self._store_services, results, strict=False):
                if isinstance(result, Exception):
                    statuses.append(HealthStatus.UNHEALTHY)
                    details[f"vector:{name}"] = str(result)
                else:
                    health = cast("Any", result)
                    statuses.append(health.status)
                    details[f"vector:{name}"] = health.status.value

            overall = (
                HealthStatus.UNHEALTHY
                if HealthStatus.UNHEALTHY in statuses
                else HealthStatus.DEGRADED
                if HealthStatus.DEGRADED in statuses
                else HealthStatus.HEALTHY
            )
            return HealthCheckResult(
                component="vector",
                status=overall,
                details=details,
                duration_ms=(time.perf_counter() - start) * 1000,
            )

        # ---- single-backend path ----
        if self._store is None:
            return HealthCheckResult(
                component="vector",
                status=HealthStatus.DEGRADED,
                message="vector store not initialized",
                duration_ms=(time.perf_counter() - start) * 1000,
            )

        try:
            store_result = await self._store.health_check(timeout=timeout)
            return HealthCheckResult(
                component="vector",
                status=store_result.status,
                details=store_result.details,
                error=store_result.error,
                duration_ms=(time.perf_counter() - start) * 1000,
            )
        except Exception as exc:  # noqa: BLE001 — best-effort health probe; any failure reports UNHEALTHY
            return HealthCheckResult(
                component="vector",
                status=HealthStatus.UNHEALTHY,
                error=str(exc),
                duration_ms=(time.perf_counter() - start) * 1000,
            )


__all__ = ["VectorProvider"]
