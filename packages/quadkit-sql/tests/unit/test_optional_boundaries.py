"""Optional-dependency boundaries: core imports without extras, hints with extras.

Base install carries no asyncpg/aiomysql/typer/pyyaml. Core SQL (root,
ORM executor, query builders, sqlite backend) must import with all of
those blocked, and each extra-gated surface must fail with an install
hint naming its extra instead of a bare ImportError/AttributeError.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

PACKAGE_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = PACKAGE_ROOT / "src"

_PROBE = """
import sys

class Blocker:
    def __init__(self, *names):
        self.names = names
    def find_module(self, name, path=None):
        if name.split(".")[0] in self.names:
            return self
        return None
    def load_module(self, name):
        raise ImportError(f"blocked for minimal-install proof: {name}")

BLOCKED = ("typer", "asyncpg", "aiomysql", "yaml")
sys.meta_path.insert(0, Blocker(*BLOCKED))
for _m in BLOCKED:
    sys.modules.pop(_m, None)

import quadkit.sql  # noqa: F401
from quadkit.sql.orm.executor import SessionExecutor  # noqa: F401
from quadkit.sql.backends.sqlite import SQLiteConnectionPool  # noqa: F401
print("core imports OK")

def expect_import_error(fn, needle):
    try:
        fn()
    except ImportError as exc:
        assert needle in str(exc), f"hint missing {needle!r}: {exc}"
        print(f"hint OK: {needle}")
        return
    raise AssertionError(f"no ImportError for {needle}")

expect_import_error(
    lambda: __import__("quadkit.sql.cli.commands"), "quadkit-sql[cli]"
)

from quadkit.sql.providers.mysql_provider import MySQLProvider
expect_import_error(
    lambda: MySQLProvider("mysql://localhost/db"), "quadkit-sql[mysql]"
)

from quadkit.sql.backends.postgres import PostgresConnectionPool
expect_import_error(
    lambda: PostgresConnectionPool(host="h"), "quadkit-sql[postgres]"
)

from quadkit.sql.migrations.orchestrator import MigrationOrchestrator
expect_import_error(
    lambda: MigrationOrchestrator(provider=None, base_path=".").discover_packages(),
    "pip install pyyaml",
)
"""


def _run_probe() -> subprocess.CompletedProcess[str]:
    """Run the minimal-install probe in a fresh interpreter."""
    full_env = dict(os.environ)
    full_env["PYTHONPATH"] = str(SRC_ROOT) + os.pathsep + full_env.get(
        "PYTHONPATH", ""
    )
    return subprocess.run(
        [sys.executable, "-c", _PROBE],
        capture_output=True,
        text=True,
        cwd=str(PACKAGE_ROOT),
        env=full_env,
        timeout=120,
    )


def test_minimal_install_core_imports() -> None:
    """Core SQL imports with all optional deps blocked."""
    proc = _run_probe()
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert "core imports OK" in proc.stdout


@pytest.mark.parametrize(
    "needle",
    [
        "quadkit-sql[cli]",
        "quadkit-sql[mysql]",
        "quadkit-sql[postgres]",
        "pip install pyyaml",
    ],
)
def test_missing_extra_hint(needle: str) -> None:
    """Each extra-gated surface names its install hint when blocked."""
    proc = _run_probe()
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert f"hint OK: {needle}" in proc.stdout
