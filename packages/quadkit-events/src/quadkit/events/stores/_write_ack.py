"""Validate database acknowledgements for event and outbox inserts."""

from __future__ import annotations

from typing import Any

from quadkit.contracts.data.sql.database import QueryResult
from quadkit.events.exceptions import EventStoreError


def require_single_insert(result: Any, message: str) -> None:
    """Require a successful provider result confirming exactly one inserted row."""
    if (
        not isinstance(result, QueryResult)
        or result.success is not True
        or type(result.row_count) is not int
        or result.row_count != 1
    ):
        raise EventStoreError(message)
