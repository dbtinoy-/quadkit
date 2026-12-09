"""`quadkit-workflow` must not import `quadkit.sql`.

The import-linter contract "regular extension packages are independent of each
other" is the boundary a user relies on: an extension package can be installed
on its own. `pause_single_use` used to import the concrete SQL providers to
compare class identity, which broke that contract and — because `quadkit-sql`
is not a declared dependency — would have raised `ModuleNotFoundError` on first
claim in an installation that did not happen to include it.

The check reads the source rather than importing it, so it also catches an
import that lives inside a function, which is exactly the shape the original
defect had.
"""

from __future__ import annotations

import ast
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[2] / "src" / "quadkit" / "workflow"


def _sql_imports() -> list[str]:
    """Every module-level or in-function import of ``quadkit.sql``."""
    found: list[str] = []
    for path in SOURCE.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith(
                "quadkit.sql"
            ):
                found.append(f"{path.name}:{node.lineno} from {node.module}")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("quadkit.sql"):
                        found.append(f"{path.name}:{node.lineno} import {alias.name}")
    return found


def test_workflow_never_imports_quadkit_sql() -> None:
    assert _sql_imports() == []
