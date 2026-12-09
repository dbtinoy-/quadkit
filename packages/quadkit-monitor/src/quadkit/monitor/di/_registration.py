"""Registration-phase methods."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from quadkit.contracts.observability.metrics import (
    MetricsBackendProtocol as MonitoringBackend,
)
from quadkit.contracts.observability.metrics import (
    MetricsCollectorProtocol as MetricsCollectorProtocol,
)
from quadkit.contracts.observability.metrics import (
    MetricsFactoryProtocol,
    MetricsRecorderProtocol,
)
from quadkit.contracts.observability.tracing import (
    TracerProtocol as TracerProtocol,
)
from quadkit.logging import get_logger
from quadkit.monitor.backends.exporters.otel_registry import (
    MetricsExporterRegistry,
    TracingExporterRegistry,
)
from quadkit.monitor.config import MonitorConfig
from quadkit.monitor.di._attrs import _MonitorAttrsMixin
from quadkit.monitor.health import HealthCheckerRegistry, HealthCheckRegistry
from quadkit.monitor.metrics.collector import (
    MetricsCollectorProtocol as _ConcreteMetricsCollector,
)
from quadkit.monitor.metrics.collector import set_default_collector
from quadkit.monitor.profiling import ProfilingRegistry
from quadkit.monitor.slo.monitor import SLOMonitor
from quadkit.monitor.slo.worker import SLOEvaluationWorker
from quadkit.monitor.tracing import Tracer

if TYPE_CHECKING:
    from quadkit.contracts import ContainerRegistrarProtocol

logger = get_logger(__name__)

_HOOK_PACKAGE_BY_NAME = {
    "cache.hit": "cache",
    "cache.miss": "cache",
    "cache.evicted": "cache",
    "event.published": "events",
    "event.handled": "events",
    "connection.acquired": "sql",
    "transaction.begin": "sql",
    "transaction.end": "sql",
    "request.received": "web",
    "response.prepared": "web",
    "server.started": "web",
    "server.stopped": "web",
    "auth.login": "auth",
    "auth.logout": "auth",
    "token.refreshed": "auth",
    "message.published": "queue",
    "message.consumed": "queue",
    "task.queued": "tasks",
    "task.completed": "tasks",
    "task.failed": "tasks",
}
_HOOK_EVENT_COUNTER_NAME = "quadkit_hook_events_total"


def _endpoint_auth_token(config: Any) -> str | None:
    """Return the configured endpoint bearer token, or ``None`` when unset.

    Args:
        config: The resolved :class:`~quadkit.monitor.config.MonitorConfig`,
            or ``None`` before late config binding.

    Returns:
        The plaintext token for the middleware to compare against, or ``None``
        when no token is configured (endpoint open, subject to the startup
        exposure check).
    """
    endpoints = getattr(config, "endpoints", None)
    token = getattr(endpoints, "auth_token", None)
    if token is None:
        return None
    # ``SecretStr`` keeps the value out of reprs/logs; the middleware needs the
    # plaintext to compare, so unwrap at this single boundary.
    get_secret = getattr(token, "get_secret_value", None)
    value = get_secret() if callable(get_secret) else str(token)
    return value or None


class _MonitorRegistrationMixin(_MonitorAttrsMixin):
    """See :class:`MonitorProvider`."""

    async def register(self, container: ContainerRegistrarProtocol) -> None:
        """Register monitoring services with the container.

        Binds all monitoring singletons into the DI container. DB-backed
        exporter wiring is deferred to ``boot()`` where the full container
        graph is available.

        Late config binding: when ``configure()`` ran with no explicit
        config, the orchestrator injects the yaml section into
        ``self.config`` before this call; compose the tracing sub-objects
        now so they reflect the real values.
        """
        from quadkit.monitor.di.provider import (
            MonitorProvider,  # noqa: PLC0415 — breaks provider<->mixin cycle
        )

        # Resolve config: an explicit config (configure(config=...)) always
        # wins; otherwise use the orchestrator-injected yaml section, then
        # defaults. Re-compose tracing so the injected values are honored.
        injected = self._config if isinstance(self._config, MonitorConfig) else None
        self._config = self._requested_config or injected or MonitorConfig()
        self._compose_tracing()

        endpoints = getattr(self._config, "endpoints", None)
        if getattr(endpoints, "allow_unauthenticated", False):
            logger.warning(
                "monitor_endpoints_allow_unauthenticated",
                hint=(
                    "health/metrics accept unauthenticated requests; "
                    "only use behind a gateway that authenticates upstream"
                ),
            )

        container.singleton(MonitorProvider, lambda: self)
        container.singleton(MetricsCollectorProtocol, lambda: self.metrics_collector)
        # Make the same instance reachable without the container: HTTP metrics
        # middleware is constructed by the web layer, not resolved.
        set_default_collector(self.metrics_collector)
        container.singleton(_ConcreteMetricsCollector, lambda: self.metrics_collector)
        container.singleton(MetricsRecorderProtocol, lambda: self.metrics_collector)
        container.singleton(MetricsFactoryProtocol, lambda: self.metrics_collector)
        container.singleton(
            TracingExporterRegistry, lambda: self._tracing_exporter_registry
        )
        container.singleton(
            MetricsExporterRegistry, lambda: self._metrics_exporter_registry
        )
        container.singleton(TracerProtocol, lambda: self.tracer)
        container.singleton(Tracer, lambda: self.tracer)
        container.singleton(MonitoringBackend, lambda: self.backend)

        # Register ObservabilityService so @traced/@metered decorators resolve
        # the real tracer and metrics collector through the container.
        from quadkit.monitor.services.core import ObservabilityService

        container.singleton(
            ObservabilityService,
            lambda: ObservabilityService(
                tracer=self.tracer,
                meter=self.metrics_collector,
            ),
        )

        # Register health infrastructure singletons. One instance, aliased:
        # the concrete class, the documented string key, the observability
        # protocol and the two admin protocols must all resolve to the *same*
        # registry, or a check added through one alias is invisible to a
        # consumer resolving another — and admin's health widget reported
        # "no health monitor registered" in every app because nothing ever
        # bound its protocols.
        from quadkit.contracts.admin import (
            HealthOverviewProtocol,
            NamedHealthCheckProtocol,
        )
        from quadkit.contracts.observability.metrics import HealthCheckRegistryProtocol

        health_registry = HealthCheckRegistry()
        container.singleton(HealthCheckRegistry, instance=health_registry)
        container.singleton("HealthCheckRegistry", instance=health_registry)
        container.singleton(HealthCheckRegistryProtocol, instance=health_registry)
        container.singleton(HealthOverviewProtocol, instance=health_registry)
        container.singleton(NamedHealthCheckProtocol, instance=health_registry)

        container.singleton(HealthCheckerRegistry, HealthCheckerRegistry())
        container.singleton(ProfilingRegistry, ProfilingRegistry())

        # MonitorModule.with_slo() declares SLOMonitor and
        # SLOEvaluationWorker in its exports=[...] list, but until this
        # binding existed nothing ever registered a container key for
        # either — they were only kept as local instance attributes,
        # created (if at all) during boot() once TaskManagerProtocol
        # availability is known. Pre-register lazy factories here so
        # resolution succeeds once boot() has populated the real
        # instances via container.bind(); boot() runs before any
        # consumer can resolve these (providers finish booting before
        # request handling starts), so this ordering is safe.
        if getattr(self._config, "slo", None) and self._config.slo.enabled:
            container.singleton(SLOMonitor, factory=self._resolve_slo_monitor)
            container.singleton(SLOEvaluationWorker, factory=self._resolve_slo_worker)

        await self._discover_backends(container)

        # Register LoggingAlertDispatcher as the default AlertDispatcherProtocol
        # when no custom or entry-point dispatcher has been bound.
        from quadkit.contracts.observability.metrics import AlertDispatcherProtocol
        from quadkit.monitor.alerts.alerting import LoggingAlertDispatcher

        if not container.has(AlertDispatcherProtocol):
            container.singleton(
                AlertDispatcherProtocol,
                LoggingAlertDispatcher(),
            )

        # Collector-backed scrape endpoint. Registered unconditionally so the
        # documented ``prometheus_metrics_app`` key exists for any app that
        # configured monitoring; an explicit PrometheusMetricsExporter below
        # overrides it (a real prometheus_client registry renders richer text
        # than the collector's fallback exposition).
        from quadkit.contracts.observability.metrics import MetricsExpositionProtocol
        from quadkit.monitor.middleware.prometheus import CollectorMetricsApp

        _collector_ref = self.metrics_collector
        # The scrape endpoint enforces the configured bearer token. Reading it
        # from config here is what makes ``endpoints.auth_token`` real: without
        # this the field would parse and change nothing, and every deployment
        # that set it would still serve /metrics openly.
        _collector_app = CollectorMetricsApp(
            metrics_collector=_collector_ref,
            auth_token=_endpoint_auth_token(self._config),
        )
        container.singleton(
            "prometheus_metrics_app",
            lambda: _collector_app,
        )
        container.singleton(
            MetricsExpositionProtocol,
            lambda: _collector_app,
        )

        # Register optional metrics exporter provided at construction time.
        if self.metrics_exporter is not None:
            container.singleton("MetricsExporter", lambda: self.metrics_exporter)

            # If it is a PrometheusMetricsExporter, also expose the ASGI
            # /metrics endpoint so web layers can mount it without importing
            # quadkit-monitor directly.
            from quadkit.monitor.backends.exporters.prometheus import (
                HAS_PROMETHEUS,
                PrometheusMetricsExporter,
            )

            if HAS_PROMETHEUS and isinstance(
                self.metrics_exporter, PrometheusMetricsExporter
            ):
                _exporter_ref = self.metrics_exporter
                container.singleton(
                    "prometheus_metrics_app",
                    lambda: _exporter_ref.metrics_app,
                )

    async def _discover_backends(self, container: ContainerRegistrarProtocol) -> None:
        """Scan the ``quadkit.monitoring.backends`` entry-point group.

        Any entry point that resolves to a
        :class:`~quadkit.di.provider.Provider` subclass is instantiated
        and its :meth:`~quadkit.di.provider.Provider.register` method is
        called, allowing third-party monitoring backend packages to
        self-register.

        Args:
            container: The DI container registrar.
        """
        import importlib.metadata as _meta

        from quadkit.di.provider import Provider as _Provider

        eps = _meta.entry_points(group="quadkit.monitoring.backends")
        for ep in eps:
            try:
                candidate = ep.load()
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "monitor_ep_load_failed",
                    entry_point=ep.name,
                    error_type=type(exc).__name__,
                )
                continue
            if not (isinstance(candidate, type) and issubclass(candidate, _Provider)):
                logger.debug(
                    "monitor_ep_skipped",
                    entry_point=ep.name,
                    reason="not a Provider subclass",
                )
                continue
            logger.debug(
                "monitor_ep_found",
                entry_point=ep.name,
                provider=candidate.__name__,
            )
            try:
                await candidate().register(container)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "monitor_ep_register_failed",
                    entry_point=ep.name,
                    provider=candidate.__name__,
                    error_type=type(exc).__name__,
                )
