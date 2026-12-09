"""Escape literal Redis key prefixes when building MATCH patterns."""

from __future__ import annotations


def escape_redis_glob(value: str) -> str:
    """Quote Redis glob metacharacters without changing the literal prefix."""
    return "".join("\\" + char if char in "*?[]\\" else char for char in value)
