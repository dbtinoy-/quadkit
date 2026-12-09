"""Exposure policy for the health and metrics endpoints.

`HealthCheckProvider` and `PrometheusMiddleware` are open by default, which is
the right default for a Kubernetes probe or a Prometheus scraper on a trusted
network — neither can always carry credentials. The problem is not the default;
it is that *nothing notices* when that default is deployed somewhere it is
wrong. Metrics leak dependency names, versions, SLO targets and traffic shape;
health leaks which backends are down. Both are reconnaissance first and
availability signal second.

This config makes the posture a startup decision rather than a code review
question. ``MonitorConfig.validate_for_environment`` turns it into a blocking
``ConfigIssue`` in production, the same mechanism the framework already uses
for the tracing warning.

The policy is deliberately *not* a boolean "secure mode". Operators need to say
which of three situations they are in:

* the endpoints are on a trusted network and no auth is needed
  (``trusted_network=True``);
* they are authenticated (``auth_token`` set);
* they are exposed, and the operator knows it and accepts the risk
  (``allow_unauthenticated=True``, meant for a proxy that authorises upstream).

Anything else in production is refused.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, ClassVar

from quadkit.config import BaseConfig
from quadkit.validation import ConfigDict, Field, SecretStr, field_validator


@dataclass(init=False)
class EndpointSecurityConfig(BaseConfig):
    """How the health and metrics endpoints are exposed.

    Attributes:
        auth_token: Shared bearer token required by both endpoints. When set,
            requests must carry ``Authorization: Bearer <token>`` or receive
            ``401``. Supplied to the middleware automatically by
            :class:`~quadkit.monitor.module.MonitorModule`.
        trusted_network: Declares that the endpoints are reachable only from a
            trusted network (probe sidecar, cluster-internal scrape). Required
            in production when no ``auth_token`` is set, so an unauthenticated
            exposure is a decision rather than an accident.
        allow_unauthenticated: Explicitly accepts an unauthenticated endpoint on
            an *untrusted* network. Use when a gateway in front of the process
            authenticates the caller. Logged at warning level at startup.
    """

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    auth_token: SecretStr | None = Field(
        None,
        description="Bearer token required by /health and /metrics; unset means no auth",
    )
    trusted_network: bool = Field(
        False,
        description=(
            "Endpoints are reachable only from a trusted network. Required in "
            "production unless auth_token is set."
        ),
    )
    allow_unauthenticated: bool = Field(
        False,
        description=(
            "Explicitly accept unauthenticated endpoints on an untrusted "
            "network (for example, a gateway authenticates upstream)."
        ),
    )

    @field_validator("auth_token", mode="before")
    @classmethod
    def _coerce_token(cls, value: Any) -> Any:
        """Accept plain strings from env/YAML; store as SecretStr.

        The token is a credential: keeping it in a ``SecretStr`` means it is
        redacted from reprs and structured logs that serialise config.
        """
        if value is None or isinstance(value, SecretStr):
            return value
        text = str(value)
        return SecretStr(text) if text else None

    def is_authenticated(self) -> bool:
        """Return True when a bearer token will be enforced."""
        return self.auth_token is not None

    def is_open(self) -> bool:
        """Return True when the endpoints will accept unauthenticated requests."""
        return not self.is_authenticated()


__all__ = ["EndpointSecurityConfig"]
