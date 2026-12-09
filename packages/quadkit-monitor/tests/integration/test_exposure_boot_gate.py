"""End-to-end: the exposure policy must stop a *real* application boot.

The unit tests pin ``validate_app_config`` directly. That is not the same
guarantee an operator relies on — what matters is that
``Application.boot()`` refuses to serve traffic. This file drives the real
lifecycle, because the failure mode being guarded against (an unauthenticated
``/metrics`` on the public internet) is only prevented if the gate is on the
path the process actually takes.
"""

from __future__ import annotations

import pytest

from quadkit import Application
from quadkit.config import QuadkitConfig
from quadkit.contracts.core.config import Environment
from quadkit.contracts.exceptions.config import ConfigurationError
from quadkit.monitor.module import MonitorModule


def _config(env: str, endpoints: dict | None = None) -> QuadkitConfig:
    """Build a root config with an optional monitor section."""
    monitor: dict = {}
    if endpoints is not None:
        monitor["endpoints"] = endpoints
    return QuadkitConfig.from_dict({"env": env, "monitor": monitor})


class TestBootGate:
    """The production gate runs inside ``Application.boot``."""

    @pytest.mark.asyncio
    async def test_production_refuses_to_boot_with_open_endpoints(self) -> None:
        """The app does not start serving with an undeclared open endpoint."""
        with pytest.raises(ConfigurationError, match="refusing to start"):
            async with Application.boot(
                modules=[MonitorModule.configure()], config=_config("production")
            ):
                pass  # pragma: no cover - boot must fail before this

    @pytest.mark.asyncio
    async def test_production_boots_when_trusted_network_is_declared(self) -> None:
        """Declaring the network posture lets the same app serve traffic."""
        config = _config("production", {"trusted_network": True})
        async with Application.boot(
            modules=[MonitorModule.configure()], config=config
        ) as app:
            assert app.state == "running"

    @pytest.mark.asyncio
    async def test_production_boots_with_a_token(self) -> None:
        """Authenticating the endpoints is the other accepted posture."""
        config = _config("production", {"auth_token": "s3cret"})
        async with Application.boot(
            modules=[MonitorModule.configure()], config=config
        ) as app:
            assert app.state == "running"

    @pytest.mark.asyncio
    async def test_production_boots_with_explicit_acknowledgement(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The third posture: acknowledged exposure boots, but warns."""
        import quadkit.monitor.di._registration as registration

        events: list[str] = []

        class _Capture:
            def warning(self, event: str, **fields: object) -> None:
                events.append(event)

            def __getattr__(self, _name: str) -> object:
                def _ignore(*args: object, **kwargs: object) -> None:
                    pass

                return _ignore

        monkeypatch.setattr(registration, "logger", _Capture())
        config = _config("production", {"allow_unauthenticated": True})
        async with Application.boot(
            modules=[MonitorModule.configure()], config=config
        ) as app:
            assert app.state == "running"
        assert "monitor_endpoints_allow_unauthenticated" in events

    @pytest.mark.asyncio
    async def test_declared_postures_do_not_warn(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Token and trusted-network boots stay silent."""
        import quadkit.monitor.di._registration as registration

        events: list[str] = []

        class _Capture:
            def warning(self, event: str, **fields: object) -> None:
                events.append(event)

            def __getattr__(self, _name: str) -> object:
                def _ignore(*args: object, **kwargs: object) -> None:
                    pass

                return _ignore

        monkeypatch.setattr(registration, "logger", _Capture())
        for endpoints in ({"auth_token": "s3cret"}, {"trusted_network": True}):
            config = _config("production", endpoints)
            async with Application.boot(
                modules=[MonitorModule.configure()], config=config
            ) as app:
                assert app.state == "running"
        assert "monitor_endpoints_allow_unauthenticated" not in events

    @pytest.mark.asyncio
    async def test_development_still_boots_without_declarations(self) -> None:
        """The gate must not add friction to local development."""
        async with Application.boot(
            modules=[MonitorModule.configure()], config=_config("development")
        ) as app:
            assert app.state == "running"

    @pytest.mark.asyncio
    async def test_the_app_with_no_monitor_section_is_unaffected(self) -> None:
        """A deployment that does not use the monitor must not be blocked."""
        async with Application.boot(
            config=QuadkitConfig.from_dict({"env": "production"})
        ) as app:
            assert app.state == "running"


class TestSectionEnvIsStamped:
    """Boot validation sees the deployment environment, not ``None``.

    A module section is loaded from a dict and has no environment of its own;
    the root's is stamped on during validation. Without that, every section's
    production guard was evaluated against ``None`` and passed.
    """

    def test_materialized_section_carries_the_root_environment(self) -> None:
        """The section config inherits production from the root."""
        from unittest.mock import MagicMock

        from quadkit.app.config_validation import _section_configs
        from quadkit.monitor.config import MonitorConfig

        sections = _section_configs(_config("production"), MagicMock())
        monitor = [s for s in sections if isinstance(s, MonitorConfig)]
        assert monitor, "the monitor section was not materialized"
        assert monitor[0].env is Environment.PRODUCTION
