"""Shared pytest configuration for the generated public workspace."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import pkgutil
import sys
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from collections.abc import Generator

_ROOT = Path(__file__).parent

# Source mode is convenient for local development. Wheel-only release checks
# must not silently import the checkout instead of the installed artifacts.
_WHEEL_ONLY = os.environ.get("QUADKIT_PUBLIC_WHEEL_ONLY") == "1"
_SOURCE_ROOTS = tuple(path.resolve() for path in _ROOT.glob("*/*/src"))
if not _WHEEL_ONLY:
    for _src in sorted(_SOURCE_ROOTS):
        _src_str = str(_src)
        if _src_str not in sys.path:
            sys.path.insert(0, _src_str)

import quadkit as _quadkit  # noqa: E402
import quadkit.contracts as _quadkit_contracts  # noqa: E402

for _namespace, _package in (
    ("quadkit", _quadkit),
    ("quadkit.contracts", _quadkit_contracts),
):
    if hasattr(_package, "__path__"):
        _package.__path__ = pkgutil.extend_path(list(_package.__path__), _namespace)

pytest_plugins = ["quadkit.testing.integration.fixtures", "pytest_asyncio"]


def _wheel_only_source_leaks() -> list[str]:
    """Find checkout source paths on sys.path or in loaded Quadkit modules."""
    leaks: set[str] = set()

    def check(value: object) -> None:
        if not isinstance(value, str) or not value:
            return
        try:
            path = Path(value).resolve()
            if any(path.is_relative_to(root) for root in _SOURCE_ROOTS):
                leaks.add(str(path))
        except (OSError, ValueError):
            leaks.add("invalid source path")

    for entry in sys.path:
        check(entry)
    for name, module in tuple(sys.modules.items()):
        if name == "quadkit" or name.startswith("quadkit."):
            check(getattr(module, "__file__", None))
            package_paths = getattr(module, "__path__", ())
            try:
                for entry in package_paths:
                    check(entry)
            except TypeError:
                leaks.add("invalid package path")
    return sorted(leaks)


def pytest_collection_finish(session: pytest.Session) -> None:
    """Fail closed if collection resolved a source module in wheel-only mode."""
    if _WHEEL_ONLY and _wheel_only_source_leaks():
        raise pytest.UsageError(
            "Wheel-only verification encountered checkout source paths"
        )


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Detect source paths or modules remaining after the tests too."""
    if _WHEEL_ONLY and _wheel_only_source_leaks():
        reporter = session.config.pluginmanager.get_plugin("terminalreporter")
        if reporter is not None:
            reporter.write_line(
                "Wheel-only verification encountered checkout source paths"
            )
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


@pytest.fixture
def anyio_backend() -> str:
    """Use asyncio for anyio-based public tests."""
    return "asyncio"


@pytest.fixture
def setup_container_context() -> Generator[Any, None, None]:
    """Provide a container in the public context registry for a test."""
    from quadkit.di import Container
    from quadkit.primitives.context import create_default_context

    container = Container()
    context = create_default_context()
    token = context.set_dynamic("container", container)
    yield container
    context.reset_dynamic("container", token)


def pytest_asyncio_loop_factories(
    config: pytest.Config, item: pytest.Item
) -> dict[str, object]:
    """Close asyncio's default executor after each public async test."""

    del config, item

    def _factory() -> asyncio.AbstractEventLoop:
        loop = asyncio.new_event_loop()
        original_close = loop.close

        def _close() -> None:
            if not loop.is_closed() and not loop.is_running():
                try:
                    loop.run_until_complete(loop.shutdown_default_executor())
                except Exception:  # noqa: BLE001 - best-effort test cleanup
                    pass
            original_close()

        loop.close = _close  # type: ignore[method-assign]
        return loop

    return {"default": _factory}
