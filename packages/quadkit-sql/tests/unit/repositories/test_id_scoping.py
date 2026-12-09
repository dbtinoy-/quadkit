"""Synthetic ID-read isolation checks for the application-level filters."""

from __future__ import annotations

from collections.abc import Iterator
import sqlite3
from typing import Any

import pytest

from quadkit.sql.context import TENANT_ID, create_db_context
from quadkit.sql.exceptions import TenantScopingError
from quadkit.sql.providers.base_provider import QueryResult
from quadkit.sql.repositories.generic_repository import GenericRepository
from quadkit.sql.row_level_security import (
    NoSecurityPolicyError,
    RowLevelSecurityPolicy,
    ScopeColumn,
)


class SQLiteProvider:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection
        self.calls: list[tuple[str, list[Any]]] = []

    async def execute_query(
        self, query: str, params: list[Any] | None = None
    ) -> QueryResult:
        self.calls.append((query, list(params or [])))
        rows = [dict(row) for row in self.connection.execute(query, params or [])]
        return QueryResult(rows, len(rows), 0.0, True)


@pytest.fixture
def provider() -> Iterator[SQLiteProvider]:
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.execute(
        "CREATE TABLE fixture (id TEXT, tenant_id TEXT, owner TEXT, deleted_at TEXT)"
    )
    connection.executemany(
        "INSERT INTO fixture VALUES (?, ?, ?, ?)",
        [
            ("own", "a", "alice", None),
            ("tenant", "b", "alice", None),
            ("owner", "a", "bob", None),
            ("deleted", "a", "alice", "x"),
        ],
    )
    try:
        yield SQLiteProvider(connection)
    finally:
        connection.close()


async def test_id_read_rejects_missing_tenant_and_rls_before_query(provider) -> None:
    context = create_db_context()
    policy = RowLevelSecurityPolicy(columns=[ScopeColumn("owner")])
    repo = GenericRepository(
        provider, "fixture", dict, multi_tenant=True, db_ctx=context, rls_policy=policy
    )
    with pytest.raises(TenantScopingError):
        await repo.find_by_id("own")
    context.set(TENANT_ID, "a")
    with pytest.raises(NoSecurityPolicyError):
        await repo.find_by_id("own")
    assert provider.calls == []


async def test_id_read_enforces_tenant_owner_and_soft_delete(provider) -> None:
    context = create_db_context()
    context.set(TENANT_ID, "a")
    policy = RowLevelSecurityPolicy(columns=[ScopeColumn("owner")])
    repo = GenericRepository(
        provider,
        "fixture",
        dict,
        multi_tenant=True,
        db_ctx=context,
        rls_policy=policy,
        soft_delete_enabled=True,
    )
    with policy.activate(owner="alice"):
        assert (await repo.get("own"))["id"] == "own"
        assert await repo.find_by_id("tenant") is None
        assert await repo.find_by_id("owner") is None
        assert await repo.find_by_id("deleted") is None
        assert (await repo.find_by_id("deleted", include_deleted=True))[
            "id"
        ] == "deleted"
        assert await repo.find_by_id("tenant", include_deleted=True) is None
        async with repo.with_admin_scope("synthetic test"):
            assert (await repo.find_by_id("owner"))["id"] == "owner"
            assert await repo.find_by_id("tenant") is None
    assert provider.calls[0][1] == ["own", "a", "alice"]


async def test_id_read_without_scope_configuration_is_unchanged(provider) -> None:
    repo = GenericRepository(provider, "fixture", dict)
    assert (await repo.find_by_id("tenant"))["id"] == "tenant"
    assert (await repo.find_by_id("deleted"))["id"] == "deleted"


def test_generic_tenant_repository_requires_injected_context(provider) -> None:
    with pytest.raises(ValueError, match="multi_tenant=True requires db_ctx"):
        GenericRepository(provider, "fixture", dict, multi_tenant=True)
