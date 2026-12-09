"""Synthetic SQLite checks for advanced repository query scoping."""

from __future__ import annotations

from collections.abc import Iterator
import sqlite3
from typing import Any

import pytest

from quadkit.sql.context import TENANT_ID, create_db_context
from quadkit.sql.exceptions import RepositoryError, TenantScopingError
from quadkit.sql.providers.base_provider import QueryResult
from quadkit.sql.repositories.base import SQLRepository
from quadkit.sql.repositories.filter_objects import F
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


class Repo(SQLRepository[dict[str, Any], str]):
    def _entity_to_dict(self, entity: dict[str, Any]) -> dict[str, Any]:
        return entity

    def _row_to_entity(self, row: dict[str, Any]) -> dict[str, Any]:
        return row


@pytest.fixture
def provider() -> Iterator[SQLiteProvider]:
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.execute(
        "CREATE TABLE fixture (id TEXT, tenant_id TEXT, owner TEXT, deleted_at TEXT, category TEXT)"
    )
    connection.executemany(
        "INSERT INTO fixture VALUES (?, ?, ?, ?, ?)",
        [
            ("a", "x", "alice", None, "red"),
            ("b", "y", "alice", None, "red"),
            ("c", "x", "bob", None, "red"),
            ("d", "x", "alice", "deleted", "red"),
            ("e", "x", "alice", None, "blue"),
        ],
    )
    try:
        yield SQLiteProvider(connection)
    finally:
        connection.close()


@pytest.mark.parametrize("operation", ["aggregate", "paginate_cursor"])
async def test_missing_scope_and_tenant_are_rejected_before_query(
    provider, operation
) -> None:
    policy = RowLevelSecurityPolicy(columns=[ScopeColumn("owner")])
    context = create_db_context()
    repo = Repo(
        provider, "fixture", multi_tenant=True, db_ctx=context, rls_policy=policy
    )
    with pytest.raises(RepositoryError) as raised:
        await getattr(repo, operation)()
    assert isinstance(raised.value.__cause__, TenantScopingError)
    context.set(TENANT_ID, "x")
    with pytest.raises(NoSecurityPolicyError):
        await getattr(repo, operation)()
    assert provider.calls == []


async def test_aggregate_groups_and_composable_filter_are_scoped(provider) -> None:
    context = create_db_context()
    context.set(TENANT_ID, "x")
    policy = RowLevelSecurityPolicy(columns=[ScopeColumn("owner")])
    repo = Repo(
        provider,
        "fixture",
        multi_tenant=True,
        db_ctx=context,
        rls_policy=policy,
        soft_delete_enabled=True,
    )
    expression = (F("id") == "b") | (F("id") == "a")
    with policy.activate(owner="alice"):
        assert await repo.aggregate() == {"count": 2}
        assert await repo.aggregate(group_by="category") == [
            {"category": "blue", "count": 1},
            {"category": "red", "count": 1},
        ]
        assert await repo.aggregate(filter_expressions=[expression]) == {"count": 1}
        async with repo.with_admin_scope("synthetic test"):
            assert await repo.aggregate() == {"count": 3}
    query, params = provider.calls[2]
    assert "GROUP BY" not in query
    assert params == ["b", "a", "x", "alice"]


async def test_cursor_items_and_total_apply_same_scope_across_pages(provider) -> None:
    context = create_db_context()
    context.set(TENANT_ID, "x")
    policy = RowLevelSecurityPolicy(columns=[ScopeColumn("owner")])
    repo = Repo(
        provider,
        "fixture",
        multi_tenant=True,
        db_ctx=context,
        rls_policy=policy,
        soft_delete_enabled=True,
    )
    with policy.activate(owner="alice"):
        first = await repo.paginate_cursor(limit=1, include_total=True)
        assert [item["id"] for item in first.items] == ["a"]
        assert first.total_count == 2
        assert first.has_more
        second = await repo.paginate_cursor(
            cursor=first.next_cursor, limit=1, include_total=True
        )
        assert [item["id"] for item in second.items] == ["e"]
        assert second.total_count == 2
        assert not second.has_more
        filtered = await repo.paginate_cursor(
            limit=5, include_total=True, category="red"
        )
        assert [item["id"] for item in filtered.items] == ["a"]
        assert filtered.total_count == 1
        async with repo.with_admin_scope("synthetic test"):
            page = await repo.paginate_cursor(limit=5, include_total=True)
            assert [item["id"] for item in page.items] == ["a", "c", "e"]
            assert page.total_count == 3
    first_query, first_params = provider.calls[0]
    assert "owner = ?" in first_query
    assert first_params == ["x", "alice", 2]
    second_query, second_params = provider.calls[2]
    assert '"id" > ?' in second_query
    assert second_params == ["x", "alice", "a", 2]


async def test_no_policy_preserves_unscoped_results(provider) -> None:
    repo = Repo(provider, "fixture")
    assert await repo.aggregate() == {"count": 5}
    page = await repo.paginate_cursor(limit=10, include_total=True)
    assert len(page.items) == 5
    assert page.total_count == 5
