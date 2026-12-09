"""Top-level monitor configuration."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, ClassVar

from quadkit.config import BaseConfig
from quadkit.contracts.core.config import ConfigIssue, Environment
from quadkit.monitor import constants as monitor_const
from quadkit.monitor.config.endpoints import EndpointSecurityConfig
from quadkit.monitor.config.enums import BackendType
from quadkit.monitor.config.exporters import (
    OpenTelemetryConfig,
    PrometheusConfig,
    SLOConfig,
)
from quadkit.monitor.config.health import HealthCheckConfig
from quadkit.monitor.config.metrics import MetricsConfig
from quadkit.monitor.config.tracing import TracingConfig
from quadkit.validation import ConfigDict, Field, SecretStr, field_validator


@dataclass(init=False)
class ErrorTrackingConfig(BaseConfig):
    """External error tracking configuration (Sentry).

    When ``dsn`` is unset (the default), error tracking is a no-op so the
    integration adds no overhead or network traffic unless explicitly
    enabled (env: ``QK_MONITOR__ERROR_TRACKING__DSN``).

    Attributes:
        dsn: Sentry DSN. Unset/empty disables error tracking entirely.
        environment: Environment tag attached to captured events.
        traces_sample_rate: Sampling rate for traces (0.0 to 1.0).
        send_default_pii: Whether to send default PII fields.
    """

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    dsn: SecretStr | None = Field(
        None,
        description="Sentry DSN; error tracking is a no-op when unset",
    )

    @field_validator("dsn", mode="before")
    @classmethod
    def _coerce_dsn(cls, value: Any) -> Any:
        """Accept plain strings from env/YAML; store as SecretStr."""
        if value is None or isinstance(value, SecretStr):
            return value
        return SecretStr(str(value))

    environment: Any = Field(
        None,
        description="Environment tag for captured events",
    )
    traces_sample_rate: float = Field(
        1.0,
        ge=0.0,
        le=1.0,
        description="Traces sample rate (0.0 to 1.0)",
    )
    send_default_pii: bool = Field(
        False,
        description="Send default PII fields to the error tracker",
    )


@dataclass(init=False)
class MonitorConfig(BaseConfig):
    """Hierarchical root configuration for Quadkit Monitor.

    Attributes:
        enabled: Whether monitoring is enabled
        name: Configuration name (default: "monitor")
        backend_type: Monitoring backend type
        metrics: Metrics configuration
        tracing: Tracing configuration
        health: Health check configuration
        slo: SLO evaluation configuration
        error_tracking: External error tracking configuration
        opentelemetry: OpenTelemetry configuration
        prometheus: Prometheus configuration
        environment: Environment name
        debug: Debug mode
    """

    config_section: ClassVar[str] = "monitor"

    model_config: ClassVar[ConfigDict] = ConfigDict(  # type: ignore[typeddict-unknown-key]  # pydantic-settings key
        env_prefix=monitor_const.ENV_PREFIX,
        env_nested_delimiter=monitor_const.ENV_NESTED_DELIMITER,
        extra="ignore",
    )

    enabled: bool = Field(True, description="Enable monitoring")
    name: str = Field(monitor_const.DEFAULT_SERVICE_NAME, description="Provider name")
    backend_type: BackendType = Field(
        BackendType.MEMORY,
        description="Monitoring backend type",
    )
    metrics: MetricsConfig = Field(
        default_factory=MetricsConfig,
        description="Metrics configuration",
    )
    tracing: TracingConfig = Field(
        default_factory=TracingConfig,
        description="Tracing configuration",
    )
    health: HealthCheckConfig = Field(
        default_factory=HealthCheckConfig,
        description="Health check configuration",
    )
    slo: SLOConfig = Field(
        default_factory=SLOConfig,
        description="SLO evaluation configuration",
    )
    error_tracking: ErrorTrackingConfig = Field(
        default_factory=ErrorTrackingConfig,
        description="External error tracking configuration",
    )
    opentelemetry: OpenTelemetryConfig = Field(
        default_factory=OpenTelemetryConfig,
        description="OpenTelemetry configuration",
    )
    prometheus: PrometheusConfig = Field(
        default_factory=PrometheusConfig,
        description="Prometheus configuration",
    )
    endpoints: EndpointSecurityConfig = Field(
        default_factory=EndpointSecurityConfig,
        description="Exposure policy for the health and metrics endpoints",
    )
    env: Environment | None = Field(default=None, description="Deployment environment")
    debug: bool = Field(False, description="Enable debug mode")

    def validate_for_environment(
        self, env: Environment | None = None
    ) -> list[ConfigIssue]:
        """Validate monitoring configuration for the given environment.

        Args:
            env: Target environment; resolved from ``self.env`` when ``None``.

        Returns:
            List of :class:`~quadkit.contracts.core.config.ConfigIssue` instances.
        """
        resolved = env or self.env
        issues: list[ConfigIssue] = []
        if resolved == Environment.PRODUCTION and not self.tracing.enabled:
            issues.append(
                ConfigIssue(
                    field="tracing.enabled",
                    message="Distributed tracing is disabled in production.",
                    severity="warning",
                    suggestion=(
                        "Set QK_MONITOR__TRACING__ENABLED=true and configure "
                        "an OTLP endpoint for production observability."
                    ),
                )
            )

        # Endpoint exposure is an error, not a warning: an unauthenticated
        # /metrics or /health reachable from outside the network leaks
        # dependency names, versions and which backends are failing. Being
        # on a trusted network is a legitimate answer, but it has to be
        # *stated* -- otherwise the open-by-default middleware posture reaches
        # production with nobody having decided it.
        endpoints = self.endpoints
        if (
            resolved == Environment.PRODUCTION
            and endpoints.is_open()
            and not endpoints.trusted_network
            and not endpoints.allow_unauthenticated
        ):
            issues.append(
                ConfigIssue(
                    field="endpoints",
                    message=(
                        "Health and metrics endpoints are unauthenticated in "
                        "production, and the deployment has not declared them "
                        "network-isolated."
                    ),
                    severity="error",
                    suggestion=(
                        "Set QK_MONITOR__ENDPOINTS__AUTH_TOKEN to require a "
                        "bearer token, or set QK_MONITOR__ENDPOINTS__TRUSTED_NETWORK=true "
                        "if the endpoints are only reachable from a trusted "
                        "network (probe sidecar, cluster-internal scrape). If a "
                        "gateway authenticates callers upstream, set "
                        "QK_MONITOR__ENDPOINTS__ALLOW_UNAUTHENTICATED=true to "
                        "acknowledge the exposure explicitly."
                    ),
                )
            )
        return issues

    def get_backend_config(self) -> OpenTelemetryConfig | PrometheusConfig | None:
        """Get the configuration for the selected backend.

        Returns:
            Backend-specific configuration or None for memory backend.
        """
        if self.backend_type == BackendType.OPENTELEMETRY:
            return self.opentelemetry
        if self.backend_type == BackendType.PROMETHEUS:
            return self.prometheus
        return None


__all__ = [
    "ErrorTrackingConfig",
    "MonitorConfig",
]
