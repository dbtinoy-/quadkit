"""Fail-closed response validation for PostgreSQL state and secret stores."""

from __future__ import annotations

from typing import Any


def rows_from(result: Any) -> list[dict[str, Any]]:
    """Require a successful provider result with consistent row metadata."""
    rows = getattr(result, "rows", None)
    count = getattr(result, "row_count", None)
    if (
        getattr(result, "success", None) is not True
        or type(count) is not int
        or count < 0
        or not isinstance(rows, list)
        or len(rows) != count
        or any(not isinstance(row, dict) for row in rows)
    ):
        raise RuntimeError("Invalid SQL store response; outcome may be unknown")
    return rows


def validate_keys(
    rows: list[dict[str, Any]], column: str, allowed: set[str]
) -> set[str]:
    """Validate unique returned identifiers without exposing them in errors."""
    found: set[str] = set()
    for row in rows:
        key = row.get(column)
        if not isinstance(key, str) or key not in allowed or key in found:
            raise RuntimeError("Invalid SQL store response; outcome may be unknown")
        found.add(key)
    return found
