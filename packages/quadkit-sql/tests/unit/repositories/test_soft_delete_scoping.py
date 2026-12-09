"""Synthetic SQLite coverage for scoped soft deletion."""

from __future__ import annotations

from collections.abc import Iterator
import sqlite3
from typing import Any
from uuid import UUID

import pytest

from quadkit.sql.context import TENANT_ID, create_db_context
from quadkit.sql.exceptions import DatabaseError, RepositoryError, TenantScopingError
from quadkit.sql.providers.base_provider import UpdateResult
from quadkit.sql.repositories.base import SQLRepository
from quadkit.sql.row_level_security import (
    NoSecurityPolicyError,
    RowLevelSecurityPolicy,
    ScopeColumn,
)


class SQLiteProvider:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection
        self.calls: list[tuple[str, list[Any]]] = []
        self.fail_result = False

    async def execute_update(
        self, table: str, data: dict[str, Any], where: str, params: list[Any]
    ) -> UpdateResult:
        self.calls.append((where, list(params)))
        if self.fail_result:
            return UpdateResult(1, 0.0, False, "synthetic error")
        assert list(data) == ["deleted_at"]
        cursor = self.connection.execute(
            f'UPDATE "{table}" SET deleted_at = ? WHERE {where}',
            [data["deleted_at"], *params],
        )
        return UpdateResult(cursor.rowcount, 0.0, True)


class Repo(SQLRepository[dict[str, Any], str]):
    def _entity_to_dict(self, entity: dict[str, Any]) -> dict[str, Any]:
        return dict(entity)

    def _row_to_entity(self, row: dict[str, Any]) -> dict[str, Any]:
        return dict(row)


@pytest.fixture
def provider() -> Iterator[SQLiteProvider]:
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute(
        "CREATE TABLE fixture (id TEXT, tenant_id TEXT, owner TEXT, deleted_at TEXT)"
    )
    db.executemany(
        "INSERT INTO fixture VALUES (?, ?, ?, ?)",
        [
            ("own", "a", "alice", None),
            ("other-tenant", "b", "alice", None),
            ("other-owner", "a", "bob", None),
            ("deleted", "a", "alice", "old"),
        ],
    )
    try:
        yield SQLiteProvider(db)
    finally:
        db.close()


async def test_missing_tenant_or_policy_rejected_before_update(provider) -> None:
    ctx = create_db_context()
    policy = RowLevelSecurityPolicy(columns=[ScopeColumn("owner")])
    repo = Repo(provider, "fixture", multi_tenant=True, db_ctx=ctx, rls_policy=policy)
    with pytest.raises(TenantScopingError, match="UPDATE"):
        await repo.soft_delete("own")
    ctx.set(TENANT_ID, "")
    with pytest.raises(TenantScopingError, match="UPDATE"):
        await repo.soft_delete("own")
    ctx.set(TENANT_ID, "a")
    with pytest.raises(NoSecurityPolicyError):
        await repo.soft_delete("own")
    assert not provider.calls


async def test_tenant_and_rls_scope_limit_updates_and_row_count(provider) -> None:
    ctx = create_db_context()
    ctx.set(TENANT_ID, "a")
    policy = RowLevelSecurityPolicy(columns=[ScopeColumn("owner")])
    repo = Repo(provider, "fixture", multi_tenant=True, db_ctx=ctx, rls_policy=policy)
    with policy.activate(owner="alice"):
        assert await repo.soft_delete("other-tenant") is False
        assert await repo.soft_delete("other-owner") is False
        assert await repo.soft_delete("missing") is False
        assert await repo.soft_delete("own") is True
        assert await repo.soft_delete("deleted") is True
    rows = {
        row["id"]: dict(row)
        for row in provider.connection.execute("SELECT * FROM fixture")
    }
    assert rows["own"]["deleted_at"] is not None
    assert rows["other-tenant"]["deleted_at"] is None
    assert rows["other-owner"]["deleted_at"] is None
    assert rows["deleted"]["deleted_at"] != "old"
    assert provider.calls[0][1] == ["other-tenant", "a", "alice"]


async def test_admin_bypass_does_not_bypass_tenant(provider) -> None:
    ctx = create_db_context()
    policy = RowLevelSecurityPolicy(columns=[ScopeColumn("owner")])
    repo = Repo(provider, "fixture", multi_tenant=True, db_ctx=ctx, rls_policy=policy)
    async with repo.with_admin_scope("synthetic test"):
        with pytest.raises(TenantScopingError):
            await repo.soft_delete("other-owner")
        assert not provider.calls
        ctx.set(TENANT_ID, "a")
        assert await repo.soft_delete("other-owner") is True
        assert await repo.soft_delete("other-tenant") is False


async def test_unconfigured_scopes_failure_result_and_uuid(provider) -> None:
    repo = Repo(provider, "fixture")
    provider.fail_result = True
    assert await repo.soft_delete("own") is False
    provider.fail_result = False
    assert await repo.soft_delete("other-tenant") is True
    uuid = UUID("550e8400-e29b-41d4-a716-446655440000")
    assert await repo.soft_delete(uuid) is False
    assert provider.calls[-1][1] == [str(uuid)]


async def test_provider_exception_is_wrapped(provider) -> None:
    repo = Repo(provider, "fixture")

    async def fail(*args: Any, **kwargs: Any) -> UpdateResult:
        raise DatabaseError("synthetic provider detail")

    provider.execute_update = fail
    with pytest.raises(RepositoryError, match="Failed to soft delete entity") as raised:
        await repo.soft_delete("own")
    assert isinstance(raised.value.__cause__, DatabaseError)


async def test_deleted_at_scope_column_is_not_changed_without_bypass(provider) -> None:
    policy = RowLevelSecurityPolicy(columns=[ScopeColumn("deleted_at")])
    repo = Repo(provider, "fixture", rls_policy=policy)
    with policy.activate(deleted_at="old"):
        with pytest.raises(ValueError, match="deleted_at"):
            await repo.soft_delete("deleted")
    assert not provider.calls
    assert (
        provider.connection.execute(
            "SELECT deleted_at FROM fixture WHERE id = 'deleted'"
        ).fetchone()[0]
        == "old"
    )
    async with repo.with_admin_scope("synthetic test"):
        assert await repo.soft_delete("deleted") is True
