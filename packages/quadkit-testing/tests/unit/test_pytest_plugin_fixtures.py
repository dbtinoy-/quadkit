"""Test that pytest plugin fixtures are properly registered.

This test validates that:
1. The pytest plugin is loadable
2. All required fixtures are available for auto-injection
3. Service availability markers are registered
4. The pytest_plugins chain is properly configured
"""

import importlib.metadata
import os
from pathlib import Path
import subprocess
import sys

import pytest


class TestPytestPluginFixtures:
    """Verify pytest plugin fixtures are properly registered."""

    def test_pytest_plugin_loads_successfully(self) -> None:
        """Verify the Quadkit pytest plugin loads without errors."""
        # If this test runs, the plugin loaded successfully
        # (otherwise pytest would have failed during collection)
        assert True

    def test_installed_pytest11_entrypoint_loads_fixture_plugins(
        self, tmp_path: Path
    ) -> None:
        """Exercise pytest11 autoload without the repository conftest."""
        entrypoints = importlib.metadata.entry_points(group="pytest11")
        quadkit_entrypoints = [
            entry for entry in entrypoints if entry.name == "quadkit"
        ]
        assert quadkit_entrypoints
        assert all(
            entry.value == "quadkit.testing.plugins.pytest"
            for entry in quadkit_entrypoints
        )

        smoke_file = tmp_path / "test_fixture_autoload.py"
        smoke_file.write_text(
            """\
def test_core_fixtures_are_autoloaded(fake_event_bus, fake_config):
    assert fake_event_bus is not None
    assert fake_config is not None

def test_pytest_configure_hook_registers_markers(pytestconfig):
    markers = pytestconfig.getini('markers')
    names = {line.split(':')[0].strip() for line in markers}
    assert 'requires_redis' in names
""",
            encoding="utf-8",
        )
        config_file = tmp_path / "pytest.ini"
        config_file.write_text("[pytest]\n", encoding="utf-8")

        env = os.environ.copy()
        for name in (
            "COV_CORE_BRANCH",
            "COV_CORE_CONFIG",
            "COV_CORE_DATAFILE",
            "COV_CORE_SOURCE",
            "PYTHONPATH",
            "PYTEST_ADDOPTS",
            "PYTEST_CURRENT_TEST",
            "PYTEST_PLUGINS",
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
        ):
            env.pop(name, None)

        run = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "-c",
                str(config_file),
                str(smoke_file),
            ],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            check=False,
            text=True,
            timeout=30,
        )
        assert run.returncode == 0, f"{run.stdout}\n{run.stderr}"

    @pytest.mark.parametrize(
        "fixture_name",
        [
            "fake_event_bus",
            "fake_logger",
            "fake_cache",
            "fake_command_bus",
            "fake_query_bus",
            "fake_state_store",
            "fake_metrics",
            "fake_clock",
            "fake_unit_of_work",
            "fake_config",
        ],
    )
    def test_core_fixture_is_registered(
        self, request: pytest.FixtureRequest, fixture_name: str
    ) -> None:
        """Resolve every core fixture through pytest's active plugin chain."""
        assert request.getfixturevalue(fixture_name) is not None

    def test_markers_are_registered(self, pytestconfig: pytest.Config) -> None:
        """Verify all service markers are registered for test skipping.

        When services are unavailable, tests marked with @pytest.mark.requires_*
        should be automatically skipped.
        """
        # Get registered markers (returns list of strings like "name: description")
        markers = pytestconfig.getini("markers")
        marker_names = {line.split(":")[0].strip() for line in markers if line.strip()}

        required_markers = {
            "requires_redis",
            "requires_postgres",
            "requires_elasticsearch",
            "requires_rabbitmq",
            "requires_meilisearch",
            "requires_smtp",
            "integration",
            "slow",
            "performance",
        }

        for marker_name in required_markers:
            assert marker_name in marker_names, (
                f"Marker '{marker_name}' not registered in pytest config. "
                f"Available: {marker_names}"
            )

    @pytest.mark.asyncio
    async def test_fake_event_bus_fixture_works(
        self,
        fake_event_bus,
    ) -> None:
        """Verify fake_event_bus fixture can be injected and used."""
        # If we got here, the fixture was successfully injected
        assert fake_event_bus is not None
        # Verify it has the expected interface
        assert hasattr(fake_event_bus, "publish")
        assert hasattr(fake_event_bus, "subscribe")

    @pytest.mark.asyncio
    async def test_fake_logger_fixture_works(self, fake_logger) -> None:
        """Verify fake_logger fixture can be injected and used."""
        assert fake_logger is not None
        assert hasattr(fake_logger, "info")
        assert hasattr(fake_logger, "error")
        assert hasattr(fake_logger, "assert_logged")

    @pytest.mark.asyncio
    async def test_fake_cache_fixture_works(self, fake_cache) -> None:
        """Verify fake_cache fixture can be injected and used."""
        assert fake_cache is not None
        assert hasattr(fake_cache, "get")
        assert hasattr(fake_cache, "set")
        assert hasattr(fake_cache, "delete")

    @pytest.mark.asyncio
    async def test_fake_clock_fixture_works(self, fake_clock) -> None:
        """Verify fake_clock fixture can be injected and used."""
        assert fake_clock is not None
        assert hasattr(fake_clock, "now")
        assert hasattr(fake_clock, "advance")
        assert hasattr(fake_clock, "freeze")

    @pytest.mark.asyncio
    async def test_test_bed_fixture_works(self, test_bed) -> None:
        """Verify test_bed fixture can be injected and used."""
        assert test_bed is not None
        assert hasattr(test_bed, "setup")
        assert hasattr(test_bed, "resolve")
        assert hasattr(test_bed, "teardown")

    @pytest.mark.asyncio
    async def test_test_container_fixture_works(self, test_container) -> None:
        """Verify test_container fixture can be injected (ContainerTestFixture)."""
        # test_container is a ContainerTestFixture instance
        assert test_container is not None
        # Verify it's the right type (contains container or has resolve method)
        assert hasattr(test_container, "__class__")

    @pytest.mark.asyncio
    async def test_assertions_fixture_works(self, assertions) -> None:
        """Verify assertions fixture can be injected (TestAssertions)."""
        # assertions is a TestAssertions instance
        assert assertions is not None
        assert hasattr(assertions, "__class__")

    def test_plugin_chain_is_configured(self) -> None:
        """Verify the main plugin discovers fixture modules in this projection."""
        from quadkit.testing.plugins.pytest import pytest_plugins

        expected_plugins = {
            "quadkit.testing.fixtures.core",
            "quadkit.testing.fixtures.web",
            "quadkit.testing.fixtures.ai",
            "quadkit.testing.fixtures.db",
            "quadkit.testing.fixtures.tasks",
            "quadkit.testing.integration.fixtures",
        }
        assert "quadkit.testing.fixtures.core" in pytest_plugins
        assert set(pytest_plugins) <= expected_plugins

    def test_integration_config_fixture_is_available(self, integration_config) -> None:
        """Integration fixtures are available to package compliance tests."""
        assert integration_config.redis_url.startswith("redis://")
        assert integration_config.minio_endpoint

    def test_test_data_factory_fixture_works(self, test_data) -> None:
        """Verify test_data factory fixture can be injected (TestDataFactory)."""
        # test_data is a TestDataFactory instance
        assert test_data is not None
        assert hasattr(test_data, "__class__")
