"""Validation for table names interpolated by SQL-backed stores."""

from __future__ import annotations

import re

_TABLE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,62}")


def validate_table_name(name: str) -> str:
    """Accept only one unquoted PostgreSQL identifier, without truncation."""
    if not isinstance(name, str) or _TABLE.fullmatch(name) is None:
        raise ValueError("Invalid SQL store table name")
    return name
