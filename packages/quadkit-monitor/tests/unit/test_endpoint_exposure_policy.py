"""Endpoint exposure policy: an open /metrics endpoint must be a decision.

The health and metrics endpoints are open by default, which is correct for a
Kubernetes probe or an in-cluster Prometheus scrape. The defect this pins is
that *nothing noticed* when that default was deployed somewhere it is wrong —
the posture was a per-middleware constructor argument, so it never appeared in
configuration review, and production accepted it silently.
"""

from __future__ import annotations

from typing import Any

import pytest

from quadkit.contracts.core.config import Environment
from quadkit.contracts.exceptions.config import ConfigurationError
from quadkit.monitor.config import MonitorConfig
from quadkit.monitor.config.endpoints import EndpointSecurityConfig


class _Logger:
    """Minimal logger for boot validation."""

    def __init__(self) -> None:
        self.warnings: list[dict[str, Any]] = []

    def warning(self, _event: str, **fields: Any) -> None:
        self.warnings.append(fields)

    def debug(self, *_args: Any, **_kwargs: Any) -> None:
        """Ignore debug records."""


def _errors(config: MonitorConfig) -> list[Any]:
    """Return the error-severity issues for *config* in production."""
    return [
        issue
        for issue in config.validate_for_environment(Environment.PRODUCTION)
        if issue.severity == "error"
    ]


class TestExposureConfig:
    """The config records the operator's intent, and defaults to open."""

    def test_open_by_default(self) -> None:
        """No token means the endpoints are open — the historical default."""
        config = EndpointSecurityConfig()
        assert config.is_open() is True
        assert config.auth_token is None

    def test_token_makes_it_authenticated(self) -> None:
        """A token switches the posture and is stored as a secret."""
        config = EndpointSecurityConfig(auth_token="s3cret")
        assert config.is_authenticated() is True
        # SecretStr keeps the value out of reprs and logs.
        assert "s3cret" not in repr(config.auth_token)

    def test_empty_token_is_treated_as_unset(self) -> None:
        """An empty env var must not create a token nobody can satisfy."""
        assert EndpointSecurityConfig(auth_token="").auth_token is None


class TestProductionGate:
    """Production refuses an unauthenticated endpoint nobody signed off on."""

    def test_bare_production_is_refused(self) -> None:
        """The default posture is an error in production, not a warning."""
        errors = _errors(MonitorConfig())
        assert len(errors) == 1
        assert errors[0].field == "endpoints"
        assert "unauthenticated" in errors[0].message
        assert "QK_MONITOR__ENDPOINTS__AUTH_TOKEN" in errors[0].suggestion

    def test_a_token_satisfies_the_gate(self) -> None:
        """Authenticating the endpoints is the primary remedy."""
        config = MonitorConfig.from_dict({"endpoints": {"auth_token": "t"}})
        assert _errors(config) == []

    def test_trusted_network_is_an_acceptable_declaration(self) -> None:
        """Cluster-internal scrapes are legitimate without auth."""
        config = MonitorConfig.from_dict({"endpoints": {"trusted_network": True}})
        assert _errors(config) == []

    def test_explicit_acknowledgement_is_an_acceptable_declaration(self) -> None:
        """A gateway that authenticates upstream is a real deployment shape."""
        config = MonitorConfig.from_dict(
            {"endpoints": {"allow_unauthenticated": True}}
        )
        assert _errors(config) == []

    @pytest.mark.parametrize(
        "env", [Environment.DEVELOPMENT, Environment.TEST, Environment.STAGING]
    )
    def test_non_production_is_not_gated(self, env: Environment) -> None:
        """Local/dev/staging keep the frictionless default."""
        assert [
            issue
            for issue in MonitorConfig().validate_for_environment(env)
            if issue.severity == "error"
        ] == []


class TestBootRefusesTheExposure:
    """The gate has to run at boot, or it is documentation with a schema."""

    def test_production_boot_refuses_open_endpoints(self) -> None:
        """An app configured for production with open endpoints cannot start."""
        from quadkit.app.config_validation import validate_app_config
        from quadkit.config import QuadkitConfig

        root = QuadkitConfig.from_dict({"env": "production", "monitor": {}})
        with pytest.raises(ConfigurationError, match="refusing to start"):
            validate_app_config(root, _Logger())

    def test_production_boot_starts_when_declared(self) -> None:
        """Declaring the network posture lets the same app start."""
        from quadkit.app.config_validation import validate_app_config
        from quadkit.config import QuadkitConfig

        root = QuadkitConfig.from_dict(
            {"env": "production", "monitor": {"endpoints": {"trusted_network": True}}}
        )
        validate_app_config(root, _Logger())  # must not raise

    def test_development_boot_is_unaffected(self) -> None:
        """The gate must not add friction outside production."""
        from quadkit.app.config_validation import validate_app_config
        from quadkit.config import QuadkitConfig

        validate_app_config(
            QuadkitConfig.from_dict({"env": "development", "monitor": {}}), _Logger()
        )  # must not raise


class TestConfiguredTokenReachesTheMiddleware:
    """A declared token that the endpoint ignores is a false sense of safety."""

    def test_registration_reads_the_configured_token(self) -> None:
        """The scrape app is built with the configured bearer token."""
        from quadkit.monitor.di._registration import _endpoint_auth_token

        config = MonitorConfig.from_dict({"endpoints": {"auth_token": "s3cret"}})
        assert _endpoint_auth_token(config) == "s3cret"

    def test_unset_token_leaves_the_endpoint_open(self) -> None:
        """No token means no enforcement, matching the documented default."""
        from quadkit.monitor.di._registration import _endpoint_auth_token

        assert _endpoint_auth_token(MonitorConfig()) is None
        assert _endpoint_auth_token(None) is None

    def test_middleware_enforces_the_token(self) -> None:
        """End to end: the token the config declares actually gates requests."""
        from quadkit.monitor.middleware.auth import is_authorized

        token = "s3cret"
        assert is_authorized({"headers": []}, token) is False
        assert (
            is_authorized({"headers": [(b"authorization", b"Bearer s3cret")]}, token)
            is True
        )
        assert (
            is_authorized({"headers": [(b"authorization", b"Bearer wrong")]}, token)
            is False
        )
