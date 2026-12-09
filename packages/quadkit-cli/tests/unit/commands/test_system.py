from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from quadkit.cli.commands.system import _resolve_callable


class TestResolveCallable:
    def test_resolve_valid_path(self) -> None:
        fn = _resolve_callable("pathlib:Path")
        assert fn is Path

    def test_resolve_invalid_path(self) -> None:
        with pytest.raises(ValueError, match="Invalid path"):
            _resolve_callable("")

    def test_resolve_bad_module(self) -> None:
        with pytest.raises(ModuleNotFoundError):
            _resolve_callable("nonexistent_module:anything")


class TestSystemCommand:
    runner = CliRunner()

    @patch("quadkit.cli.commands.system.Path.exists", return_value=False)
    def test_info(self, mock_exists: MagicMock) -> None:
        from quadkit.cli.commands.system import app as system_app

        result = self.runner.invoke(system_app, ["info"])
        assert result.exit_code == 0
        assert "Python Version" in result.stdout

    @patch("quadkit.cli.commands.system.Path.exists", return_value=True)
    def test_info_with_config(self, mock_exists: MagicMock) -> None:
        from quadkit.cli.commands.system import app as system_app

        result = self.runner.invoke(system_app, ["info"])
        assert result.exit_code == 0
        assert "Project Config" in result.stdout

    @patch("quadkit.cli.commands.system.run_health_checks", return_value={})
    @patch("quadkit.cli.contributors.runtime.ContributorRuntime")
    def test_doctor(self, mock_runtime_cls: MagicMock, mock_checks: MagicMock) -> None:
        mock_runtime = MagicMock()
        mock_runtime.doctor_checks = []
        mock_runtime_cls.from_entry_points.return_value = mock_runtime
        from quadkit.cli.commands.system import app as system_app

        with patch("quadkit.cli.commands.system.Path.exists", return_value=False):
            result = self.runner.invoke(system_app, ["doctor"])
        assert result.exit_code == 0

    @patch("quadkit.cli.commands.system.OutputManager")
    @patch("code.interact")
    def test_shell(self, mock_interact: MagicMock, mock_console: MagicMock) -> None:
        from quadkit.cli.commands.system import app as system_app

        result = self.runner.invoke(system_app, ["shell"])
        assert result.exit_code == 0

    @patch("quadkit.cli.commands.system.OutputManager")
    @patch("quadkit.cli.commands.system.Path.exists", return_value=False)
    def test_providers_no_config(
        self, mock_exists: MagicMock, mock_console: MagicMock
    ) -> None:
        from quadkit.cli.commands.system import app as system_app

        result = self.runner.invoke(system_app, ["providers"])
        assert result.exit_code == 0

    @patch("quadkit.cli.commands.system.OutputManager")
    def test_providers_with_config(self, mock_console: MagicMock) -> None:
        from unittest.mock import mock_open as mock_open_factory

        from quadkit.cli.commands.system import app as system_app

        with (
            patch("quadkit.cli.commands.system.Path.exists", return_value=True),
            patch(
                "builtins.open",
                mock_open_factory(read_data="database:\n  url: sqlite:///dev.db"),
            ),
        ):
            result = self.runner.invoke(system_app, ["providers"])
            assert result.exit_code == 0

    @patch("quadkit.cli.commands.system.Path.exists", return_value=True)
    def test_health_no_project(self, mock_exists: MagicMock) -> None:
        from quadkit.cli.commands.system import app as system_app

        with (
            patch("quadkit.cli.commands.system.run_health_checks", return_value={}),
            patch(
                "quadkit.cli.contributors.runtime.ContributorRuntime",
            ) as mock_runtime_cls,
        ):
            mock_runtime = MagicMock()
            mock_runtime.health_checks = []
            mock_runtime_cls.from_entry_points.return_value = mock_runtime
            result = self.runner.invoke(system_app, ["health"])
            assert result.exit_code == 0


class TestNoSecretLeakInErrors:
    runner = CliRunner()

    def test_doctor_check_failure_scrubs_secrets(self) -> None:
        """A contributor check raising a DSN-bearing error must not leak it."""
        from quadkit.cli.commands.system import app as system_app

        class Boom:
            name = "leaky-check"
            check_path = "nonexistent_mod:fn"

        with (
            patch(
                "quadkit.cli.commands.system.run_health_checks",
                return_value={},
            ),
            patch(
                "quadkit.cli.contributors.runtime.ContributorRuntime.from_entry_points"
            ) as mock_ep,
            patch(
                "quadkit.cli.commands.system._resolve_callable",
                side_effect=RuntimeError(
                    "dial postgres://admin:s3cret-doctor@db:5432/app failed"
                ),
            ),
        ):
            mock_ep.return_value.doctor_checks = [Boom()]
            result = self.runner.invoke(system_app, ["doctor"])

        assert result.exit_code == 1  # the failing check fails the run
        assert "s3cret-doctor" not in result.output
        assert "<redacted>" in result.output

    def test_providers_yaml_failure_scrubs_secrets(self) -> None:
        """A yaml parse error carrying secrets must not leak them."""
        import yaml

        from quadkit.cli.commands.system import app as system_app

        with (
            patch(
                "quadkit.cli.commands.system.Path.exists",
                return_value=True,
            ),
            patch("builtins.open", create=True) as mock_open,
            patch.object(
                yaml,
                "safe_load",
                side_effect=yaml.YAMLError("bad line: token=s3cret-yaml"),
            ),
        ):
            mock_open.return_value.__enter__.return_value = MagicMock()
            result = self.runner.invoke(system_app, ["providers"])

        assert result.exit_code == 0
        assert "s3cret-yaml" not in result.output
        assert "<redacted>" in result.output
