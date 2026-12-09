"""Regression tests for the three boot/DI findings from the core review.

Each test pins a *behaviour* the review called out, not a line. The shared
theme is that all three were invisible: a shadowed name that happened to
resolve, a default that happened to be reached, and a diagnostic that happened
to be harmless in development and harmful in production.

1. ``Application.start()`` must run the registered-secrets validation, and must
   not do so through a local name that shadows the mixin method it calls.
2. ``Container.singleton`` must honour ``validate_on_register`` the way
   ``transient`` and ``scoped`` do, instead of validating unconditionally.
3. A boot failure must not write a traceback to stderr unless ``app.debug`` is
   on -- the traceback is where bound config (DSNs, tokens) becomes visible.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest

from quadkit.app.base import Application, AppState
from quadkit.config import QuadkitConfig
from quadkit.contracts.core.config import Environment


class TestSecretsValidationWiring:
    """The lifecycle callback must reach the real validation."""

    async def test_registered_secrets_are_validated_on_boot(self) -> None:
        """``start()`` wires a callback that calls the mixin method.

        The callback used to be a local ``def _validate_secrets`` calling
        ``self._validate_secrets()``: correct only because attribute lookup beat
        the local name. Renaming either side would have silently disabled
        secrets validation during boot.
        """
        app = Application(config=QuadkitConfig(env=Environment.DEVELOPMENT))
        # A registered secret is what makes the guard run at all.
        app._registered_secrets["DATABASE_URL"] = "postgres://user:pw@h/db"

        calls: list[str] = []
        original = Application._validate_secrets

        def _spy(self: Application) -> None:
            calls.append("validated")

        with patch.object(Application, "_validate_secrets", _spy):
            await app.start()
            assert app.state == AppState.RUNNING
            await app.stop()

        assert calls, "boot must run the secrets validation callback"
        assert original is not None  # keeps the reference explicit for readers

    async def test_no_secrets_registered_skips_validation(self) -> None:
        """Nothing registered means nothing to validate -- and no crash."""
        app = Application(config=QuadkitConfig(env=Environment.DEVELOPMENT))

        calls: list[str] = []

        def _spy(self: Application) -> None:
            calls.append("validated")

        with patch.object(Application, "_validate_secrets", _spy):
            await app.start()
            await app.stop()

        assert calls == []


class TestSingletonValidateDefault:
    """The three lifetimes must agree on how the default is decided."""

    @pytest.mark.parametrize("lifetime", ["singleton", "transient", "scoped"])
    def test_validate_none_falls_back_to_container_setting(self, lifetime: str) -> None:
        from quadkit.di.container.container import Container

        container = Container(validate_on_register=False)
        seen: list[bool] = []
        registrar = container._registrar
        original = getattr(registrar, lifetime)

        def _spy(*args: Any, **kwargs: Any) -> None:
            seen.append(kwargs["validate"])
            return original(*args, **kwargs)

        with patch.object(registrar, lifetime, _spy):
            if lifetime == "singleton":
                container.singleton(dict, {}, validate=None)
            else:
                getattr(container, lifetime)(dict, dict)

        assert seen == [False], (
            f"{lifetime} ignored validate_on_register=False when validate=None"
        )

    def test_singleton_explicit_validate_still_wins(self) -> None:
        """An explicit argument must override the container setting."""
        from quadkit.di.container.container import Container

        container = Container(validate_on_register=False)
        seen: list[bool] = []
        registrar = container._registrar
        original = registrar.singleton

        def _spy(*args: Any, **kwargs: Any) -> None:
            seen.append(kwargs["validate"])
            return original(*args, **kwargs)

        with patch.object(registrar, "singleton", _spy):
            container.singleton(dict, {}, validate=True)

        assert seen == [True]

    def test_default_container_still_validates(self) -> None:
        """``validate_on_register`` defaults True, so the default behaviour is
        unchanged by normalising the signature -- the fix only makes the
        *inconsistent* case consistent."""
        from quadkit.di.container.container import Container

        container = Container()
        seen: list[bool] = []
        registrar = container._registrar
        original = registrar.singleton

        def _spy(*args: Any, **kwargs: Any) -> None:
            seen.append(kwargs["validate"])
            return original(*args, **kwargs)

        with patch.object(registrar, "singleton", _spy):
            container.singleton(dict, {})

        assert seen == [True]


class TestBootFailureDiagnostics:
    """A boot traceback must not reach stderr unless debugging."""

    async def test_no_traceback_on_stderr_without_debug(self, capsys) -> None:
        """Production: the failure stays in the structured log."""
        app = Application(config=QuadkitConfig(env=Environment.PRODUCTION))

        async def _boom(**kwargs: Any) -> Any:
            raise RuntimeError("postgres://app:hunter2@db.internal/prod refused")

        with patch.object(app._lifecycle, "boot", _boom):
            with pytest.raises(RuntimeError):
                await app.start()

        captured = capsys.readouterr()
        assert "APPLICATION BOOT FAILED" not in captured.err
        assert "hunter2" not in captured.err, (
            "a bound DSN must not reach stderr on a production boot failure"
        )

    async def test_traceback_is_written_when_debug_enabled(self, capsys) -> None:
        """Development: the banner is the point, so it must still appear."""
        app = Application(config=QuadkitConfig(env=Environment.DEVELOPMENT, debug=True))

        async def _boom(**kwargs: Any) -> Any:
            raise RuntimeError("boom")

        with patch.object(app._lifecycle, "boot", _boom):
            with pytest.raises(RuntimeError):
                await app.start()

        captured = capsys.readouterr()
        assert "APPLICATION BOOT FAILED" in captured.err

    def test_unreadable_config_counts_as_not_debug(self) -> None:
        """Failing closed keeps the traceback off stderr."""
        app = Application(config=QuadkitConfig(env=Environment.DEVELOPMENT))

        class _Exploding:
            def get_section(self, *args: Any, **kwargs: Any) -> Any:
                raise RuntimeError("no config")

        app._config = _Exploding()  # type: ignore[assignment]
        assert app._debug_enabled() is False
