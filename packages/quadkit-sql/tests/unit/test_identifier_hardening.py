"""Tests for SQL identifier hardening."""

from __future__ import annotations

import pytest

from quadkit.contracts.data.sql.sql import InvalidIdentifierError
from quadkit.sql.outbox.store import SQLOutboxStore


def test_outbox_store_rejects_unsafe_table_name() -> None:
    with pytest.raises(InvalidIdentifierError):
        SQLOutboxStore(object(), table="events; DROP TABLE users")


@pytest.mark.asyncio
async def test_schema_manager_rejects_unsafe_column_type() -> None:
    from quadkit.sql.providers.schema_manager import SchemaManager

    class _Crud:
        provider = None

    sm = SchemaManager(_Crud())  # type: ignore[arg-type]
    # Patch executor path by calling create_table and expecting validation failure
    with pytest.raises(ValueError, match="Unsafe column type"):
        await sm.create_table("t", {"name": "TEXT; DROP TABLE x"})
