"""SQLUserStore can use a schema provisioned independently of its runtime role."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from quadkit.auth.exceptions import EmailExistsError
from quadkit.auth.storage import SQLUserStore
from quadkit.contracts.data.sql.database import QueryResult
from quadkit.contracts.exceptions import DatabaseError
from quadkit.sql.providers.sqlite_provider import SQLiteProvider


def test_external_schema_mode_uses_existing_columns_and_indexes(tmp_path: Path) -> None:
    async def check() -> None:
        provider = SQLiteProvider(str(tmp_path / "users.sqlite"))
        await provider.connect()
        try:
            await SQLUserStore(provider).initialize()
            store = SQLUserStore(provider, create_schema=False)
            await store.initialize()
            assert store.initialized
            first = await store.create_user("fixture", "fixture@example.invalid", None)
            assert (await store.get_user_by_id(first.user_id)) is not None
            with pytest.raises(EmailExistsError):
                await store.create_user("other", "fixture@example.invalid", None)
        finally:
            await provider.disconnect()

    asyncio.run(check())


def test_external_schema_mode_rejects_missing_table_and_columns(tmp_path: Path) -> None:
    async def check() -> None:
        provider = SQLiteProvider(str(tmp_path / "missing.sqlite"))
        await provider.connect()
        try:
            store = SQLUserStore(provider, create_schema=False)
            with pytest.raises(DatabaseError):
                await store.initialize()
            assert not store.initialized
            await provider.execute("CREATE TABLE users (user_id TEXT)")
            with pytest.raises(DatabaseError):
                await store.initialize()
            assert not store.initialized
        finally:
            await provider.disconnect()

    asyncio.run(check())


def test_external_schema_rejects_reported_query_failure() -> None:
    async def check() -> None:
        response = QueryResult(rows=[], row_count=0, execution_time=0, success=False)
        provider = SimpleNamespace(execute_query=AsyncMock(return_value=response))
        store = SQLUserStore(provider, create_schema=False)
        with pytest.raises(
            RuntimeError, match="identity store database operation failed"
        ):
            await store.initialize()
        assert not store.initialized

    asyncio.run(check())
