"""Synthetic SQLite checks for specification query scoping."""

from __future__ import annotations

from collections.abc import Iterator
import sqlite3
from typing import Any

import pytest

from quadkit.sql.context import TENANT_ID, create_db_context
from quadkit.sql.exceptions import TenantScopingError
from quadkit.sql.providers.base_provider import QueryResult
from quadkit.sql.repositories.base import SQLRepository
from quadkit.sql.row_level_security import (
    NoSecurityPolicyError,
    RowLevelSecurityPolicy,
    ScopeColumn,
)
from quadkit.sql.specification import FieldEquals, RawSpecification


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
        "CREATE TABLE fixture (id TEXT, tenant_id TEXT, owner TEXT, deleted_at TEXT)"
    )
    connection.executemany(
        "INSERT INTO fixture VALUES (?, ?, ?, ?)",
        [
            ("own", "a", "alice", None),
            ("other-tenant", "b", "alice", None),
            ("other-owner", "a", "bob", None),
            ("deleted", "a", "alice", "deleted"),
        ],
    )
    try:
        yield SQLiteProvider(connection)
    finally:
        connection.close()


def _ids(rows: list[dict[str, Any]]) -> set[str]:
    return {row["id"] for row in rows}


@pytest.mark.parametrize("operation", ["find_by_spec", "count_by_spec"])
async def test_missing_scope_and_tenant_fail_before_query(provider, operation) -> None:
    policy = RowLevelSecurityPolicy(columns=[ScopeColumn("owner")])
    context = create_db_context()
    repo = Repo(
        provider, "fixture", multi_tenant=True, db_ctx=context, rls_policy=policy
    )
    spec = RawSpecification("1 = 1", trusted=True)
    with pytest.raises(TenantScopingError):
        await getattr(repo, operation)(spec)
    context.set(TENANT_ID, "a")
    with pytest.raises(NoSecurityPolicyError):
        await getattr(repo, operation)(spec)
    assert provider.calls == []


async def test_scope_tenant_deleted_and_or_expressions(provider) -> None:
    policy = RowLevelSecurityPolicy(columns=[ScopeColumn("owner")])
    context = create_db_context()
    context.set(TENANT_ID, "a")
    repo = Repo(
        provider,
        "fixture",
        multi_tenant=True,
        db_ctx=context,
        rls_policy=policy,
        soft_delete_enabled=True,
    )
    all_rows = RawSpecification(
        "id = ? OR id != ?", ["other-tenant", "does-not-exist"], trusted=True
    )
    composite = FieldEquals("id", "other-tenant") | FieldEquals("id", "own")
    with policy.activate(owner="alice"):
        assert _ids(await repo.find_by_spec(all_rows)) == {"own"}
        assert await repo.count_by_spec(all_rows) == 1
        assert _ids(await repo.find_by_spec(composite)) == {"own"}
        assert await repo.count_by_spec(composite) == 1
        assert _ids(await repo.find_by_spec(all_rows, include_deleted=True)) == {
            "own",
            "deleted",
        }
        assert await repo.count_by_spec(all_rows, include_deleted=True) == 2
        async with repo.with_admin_scope("synthetic test"):
            assert _ids(await repo.find_by_spec(all_rows)) == {"own", "other-owner"}
            assert await repo.count_by_spec(all_rows) == 2
    query, params = provider.calls[0]
    assert "WHERE (id = ? OR id != ?)" in query
    assert params == ["other-tenant", "does-not-exist", "a", "alice"]


async def test_unconfigured_filters_leave_rows_unchanged(provider) -> None:
    repo = Repo(provider, "fixture")
    spec = RawSpecification("1 = 1", trusted=True)
    assert len(await repo.find_by_spec(spec)) == 4
    assert await repo.count_by_spec(spec) == 4


async def test_raw_spec_params_are_not_mutated_by_scopes_or_pagination(
    provider,
) -> None:
    policy = RowLevelSecurityPolicy(columns=[ScopeColumn("owner")])
    repo = Repo(provider, "fixture", rls_policy=policy)
    spec = RawSpecification("tenant_id = ?", ["a"], trusted=True)
    with policy.activate(owner="alice"):
        first = await repo.find_by_spec(spec, sort_by="id", limit=1, offset=1)
        second = await repo.find_by_spec(spec, sort_by="id", limit=1, offset=1)
        assert first == second
        assert await repo.count_by_spec(spec) == 2
    assert spec.to_sql()[1] == ["a"]
    assert provider.calls[0][1] == ["a", "alice", 1, 1]
    assert provider.calls[1][1] == ["a", "alice", 1, 1]
    assert provider.calls[2][1] == ["a", "alice"]
