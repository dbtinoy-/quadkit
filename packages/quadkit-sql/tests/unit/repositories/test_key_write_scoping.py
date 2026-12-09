"""Synthetic SQLite regressions for key-based write predicates."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import asdict, dataclass
import sqlite3
from typing import Any

import pytest

from quadkit.contracts.data.identifiers import Delta
from quadkit.sql.context import TENANT_ID, create_db_context
from quadkit.sql.exceptions import OptimisticLockError, TenantScopingError
from quadkit.sql.providers.base_provider import DeleteResult, UpdateResult
from quadkit.sql.repositories.base import SQLRepository
from quadkit.sql.row_level_security import (
    NoSecurityPolicyError,
    RowLevelSecurityPolicy,
    ScopeColumn,
)


@dataclass
class Versioned:
    id: str
    value: str
    version: int = 1


class Provider:
    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db
        self.writes: list[tuple[str, list[Any]]] = []

    async def get_table_columns(self, table: str) -> list[dict[str, Any]]:
        return [dict(row) for row in self.db.execute(f'PRAGMA table_info("{table}")')]

    async def execute_update(
        self, table: str, data: dict[str, Any], where: str, params: list[Any]
    ) -> UpdateResult:
        self.writes.append((where, list(params)))
        assignments = ", ".join(f'"{name}" = ?' for name in data)
        cursor = self.db.execute(
            f'UPDATE "{table}" SET {assignments} WHERE {where}',
            [*data.values(), *params],
        )
        return UpdateResult(cursor.rowcount, 0.0, True)

    async def execute_delete(
        self, table: str, where: str, params: list[Any]
    ) -> DeleteResult:
        self.writes.append((where, list(params)))
        cursor = self.db.execute(f'DELETE FROM "{table}" WHERE {where}', params)
        return DeleteResult(cursor.rowcount, 0.0, True)


class Repo(SQLRepository[Any, str]):
    def _entity_to_dict(self, entity: Any) -> dict[str, Any]:
        return dict(entity) if isinstance(entity, dict) else asdict(entity)

    def _row_to_entity(self, row: dict[str, Any]) -> Any:
        return dict(row)


@pytest.fixture
def provider() -> Iterator[Provider]:
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute(
        "CREATE TABLE fixture (id TEXT PRIMARY KEY, tenant_id TEXT, owner TEXT, "
        "value TEXT, version INTEGER)"
    )
    db.executemany(
        "INSERT INTO fixture VALUES (?, ?, ?, ?, 1)",
        [
            ("own", "a", "alice", "old"),
            ("other-tenant", "b", "alice", "old"),
            ("other-owner", "a", "bob", "old"),
        ],
    )
    try:
        yield Provider(db)
    finally:
        db.close()


def configured(provider: Provider) -> tuple[Repo, Any, RowLevelSecurityPolicy]:
    ctx = create_db_context()
    policy = RowLevelSecurityPolicy(columns=[ScopeColumn("owner")])
    return (
        Repo(provider, "fixture", multi_tenant=True, db_ctx=ctx, rls_policy=policy),
        ctx,
        policy,
    )


async def test_missing_scopes_rejected_without_write(provider: Provider) -> None:
    repo, ctx, policy = configured(provider)
    for tenant in (None, ""):
        if tenant is not None:
            ctx.set(TENANT_ID, tenant)
        with policy.activate(owner="alice"):
            with pytest.raises(TenantScopingError, match="UPDATE"):
                await repo.update({"id": "own", "value": "new"})
            with pytest.raises(TenantScopingError, match="UPDATE"):
                await repo.update(Versioned("own", "new"))
            with pytest.raises(TenantScopingError, match="DELETE"):
                await repo.delete_by_id("own")
    ctx.set(TENANT_ID, "a")
    with pytest.raises(NoSecurityPolicyError):
        await repo.update({"id": "own", "value": "new"})
    with pytest.raises(NoSecurityPolicyError):
        await repo.update(Versioned("own", "new"))
    with pytest.raises(NoSecurityPolicyError):
        await repo.delete_by_id("own")
    assert not provider.writes


def test_absent_db_context_rejected_at_construction(provider: Provider) -> None:
    with pytest.raises(ValueError, match="requires db_ctx"):
        Repo(provider, "fixture", multi_tenant=True)
    assert not provider.writes


async def test_standard_update_and_delete_are_filtered(provider: Provider) -> None:
    repo, ctx, policy = configured(provider)
    ctx.set(TENANT_ID, "a")
    hooks: list[Any] = []

    async def hook(entity: Any) -> None:
        hooks.append(entity)

    repo._post_save_hooks = [hook]
    with policy.activate(owner="alice"):
        # Standard update's existing return and hook do not imply a matched row.
        denied = {"id": "other-tenant", "value": "new"}
        assert await repo.update(denied) is denied
        await repo.update({"id": "other-owner", "value": "new"})
        assert len(hooks) == 2
        assert await repo.delete_by_id("other-tenant") is False
        assert await repo.delete_by_id("other-owner") is False
        await repo.update({"id": "own", "value": "new"})
        assert (
            provider.db.execute("SELECT value FROM fixture WHERE id='own'").fetchone()[
                0
            ]
            == "new"
        )
        assert await repo.delete_by_id("own") is True
    rows = {r["id"]: r["value"] for r in provider.db.execute("SELECT * FROM fixture")}
    assert rows == {"other-tenant": "old", "other-owner": "old"}
    assert provider.writes[0][1] == ["other-tenant", "a", "alice"]


async def test_versioned_update_scope_and_no_match(provider: Provider) -> None:
    repo, ctx, policy = configured(provider)
    ctx.set(TENANT_ID, "a")
    with policy.activate(owner="alice"):
        for key in ("other-tenant", "other-owner", "missing"):
            entity = Versioned(key, "new")
            with pytest.raises(OptimisticLockError):
                await repo.update(entity)
            assert entity.version == 1
        own = Versioned("own", "new")
        assert await repo.update(own) is own
        assert own.version == 2
        with pytest.raises(OptimisticLockError):
            await repo.update(Versioned("own", "stale"))
    assert provider.writes[0][1] == ["other-tenant", 1, "a", "alice"]
    rows = {
        r["id"]: (r["value"], r["version"])
        for r in provider.db.execute("SELECT * FROM fixture")
    }
    assert rows == {
        "own": ("new", 2),
        "other-tenant": ("old", 1),
        "other-owner": ("old", 1),
    }


async def test_admin_bypass_preserves_tenant_requirement(provider: Provider) -> None:
    repo, ctx, _ = configured(provider)
    async with repo.with_admin_scope("synthetic test"):
        with pytest.raises(TenantScopingError):
            await repo.update({"id": "own", "value": "new"})
        with pytest.raises(TenantScopingError):
            await repo.update(Versioned("own", "new"))
        with pytest.raises(TenantScopingError):
            await repo.delete_by_id("own")
        ctx.set(TENANT_ID, "a")
        await repo.update(Versioned("other-owner", "new"))
        assert await repo.delete_by_id("other-tenant") is False
        assert await repo.delete_by_id("other-owner") is True


@dataclass
class ScopedVersioned:
    id: str
    tenant_id: Any
    owner: Any
    version: int = 1


async def test_scope_assignments_are_checked_before_key_update(
    provider: Provider,
) -> None:
    repo, ctx, policy = configured(provider)
    ctx.set(TENANT_ID, "a")
    with policy.activate(owner="alice"):
        for data in (
            {"tenant_id": "b"},
            {"tenant_id": None},
            {"TENANT_ID": "b"},
            {"owner": "bob"},
            {"owner": None},
            {"OWNER": "bob"},
            {"owner": Delta("owner", 1)},
            {"tenant_id": Delta("tenant_id", 1)},
        ):
            with pytest.raises((TenantScopingError, ValueError)):
                await repo.update({"id": "own", **data})
        for tenant, owner in (("b", "alice"), ("a", "bob"), ("a", None)):
            entity = ScopedVersioned("own", tenant, owner)
            with pytest.raises((TenantScopingError, ValueError)):
                await repo.update(entity)
            assert entity.version == 1
        assert not provider.writes
        await repo.update(
            {"id": "own", "TENANT_ID": "a", "OWNER": "alice", "value": "new"}
        )
        entity = ScopedVersioned("own", "a", "alice")
        await repo.update(entity)
        assert entity.version == 2
    row = provider.db.execute(
        "SELECT tenant_id, owner, value FROM fixture WHERE id='own'"
    ).fetchone()
    assert tuple(row) == ("a", "alice", "new")


async def test_conditional_update_scope_assignments(provider: Provider) -> None:
    repo, ctx, policy = configured(provider)
    ctx.set(TENANT_ID, "a")
    with pytest.raises(NoSecurityPolicyError):
        await repo.update_where({"owner": "alice"}, id="own")
    with policy.activate(owner="alice"):
        for data in (
            {"TENANT_ID": "b"},
            {"tenant_id": None},
            {"owner": "bob"},
            {"OWNER": None},
            {"owner": Delta("owner", 1)},
        ):
            with pytest.raises((TenantScopingError, ValueError)):
                await repo.update_where(data, id="own")
        assert not provider.writes
        assert (
            await repo.update_where(
                {"tenant_id": "a", "owner": "alice", "value": "new"}, id="own"
            )
            == 1
        )
        assert await repo.update_where({"value": "denied"}, id="other-tenant") == 0
        assert await repo.update_where({"value": "denied"}, id="other-owner") == 0
    rows = {r["id"]: r["value"] for r in provider.db.execute("SELECT * FROM fixture")}
    assert rows == {"own": "new", "other-tenant": "old", "other-owner": "old"}


async def test_admin_bypass_permits_rls_move_but_not_tenant_move(
    provider: Provider,
) -> None:
    repo, ctx, _ = configured(provider)
    ctx.set(TENANT_ID, "a")
    async with repo.with_admin_scope("synthetic test"):
        with pytest.raises(TenantScopingError):
            await repo.update({"id": "own", "tenant_id": "b"})
        with pytest.raises(TenantScopingError):
            await repo.update_where({"TENANT_ID": "b"}, id="own")
        assert not provider.writes
        await repo.update({"id": "own", "owner": "bob"})
        assert await repo.update_where({"owner": "alice"}, id="own") == 1


async def test_no_scope_settings_leave_assignments_unchanged(
    provider: Provider,
) -> None:
    repo = Repo(provider, "fixture")
    await repo.update({"id": "own", "tenant_id": "b", "owner": "bob"})
    assert await repo.update_where({"tenant_id": "a", "owner": "alice"}, id="own") == 1


async def test_conditional_update_requires_tenant_even_under_bypass(
    provider: Provider,
) -> None:
    repo, _, policy = configured(provider)
    with policy.activate(owner="alice"):
        with pytest.raises(TenantScopingError):
            await repo.update_where({"value": "new"}, id="own")
    async with repo.with_admin_scope("synthetic test"):
        with pytest.raises(TenantScopingError):
            await repo.update_where({"value": "new"}, id="own")
    assert not provider.writes


async def test_scope_column_also_declared_as_tenant(provider: Provider) -> None:
    ctx = create_db_context()
    ctx.set(TENANT_ID, "a")
    policy = RowLevelSecurityPolicy(columns=[ScopeColumn("tenant_id")])
    repo = Repo(provider, "fixture", multi_tenant=True, db_ctx=ctx, rls_policy=policy)
    with policy.activate(tenant_id="b"):
        with pytest.raises(ValueError, match="does not match"):
            await repo.update({"id": "own", "tenant_id": "a"})
        with pytest.raises(TenantScopingError):
            await repo.update({"id": "own", "tenant_id": "b"})
    assert not provider.writes
    with policy.activate(tenant_id="a"):
        await repo.update({"id": "own", "tenant_id": "a"})


async def test_read_only_fields_are_not_written_or_validated(
    provider: Provider,
) -> None:
    repo, ctx, policy = configured(provider)
    ctx.set(TENANT_ID, "a")
    repo.read_only_fields = ["tenant_id", "owner"]
    with policy.activate(owner="alice"):
        await repo.update(
            {"id": "own", "tenant_id": "b", "owner": "bob", "value": "new"}
        )
    row = provider.db.execute(
        "SELECT tenant_id, owner, value FROM fixture WHERE id='own'"
    ).fetchone()
    assert tuple(row) == ("a", "alice", "new")


async def test_each_declared_rls_column_is_checked(provider: Provider) -> None:
    policy = RowLevelSecurityPolicy(
        columns=[ScopeColumn("owner"), ScopeColumn("value")]
    )
    repo = Repo(provider, "fixture", rls_policy=policy)
    with policy.activate(owner="alice", value="old"):
        with pytest.raises(ValueError, match="value"):
            await repo.update({"id": "own", "owner": "alice", "value": "new"})
        with pytest.raises(ValueError, match="owner"):
            await repo.update_where({"owner": "bob", "value": "old"}, id="own")
        assert not provider.writes
        assert (
            await repo.update_where({"owner": "alice", "value": "old"}, id="own") == 1
        )
    with policy.activate(owner=None, value="old"):
        with pytest.raises(ValueError, match="owner"):
            await repo.update({"id": "own", "owner": None})


async def test_version_as_scope_column_cannot_be_incremented(
    provider: Provider,
) -> None:
    policy = RowLevelSecurityPolicy(columns=[ScopeColumn("version")])
    repo = Repo(provider, "fixture", rls_policy=policy)
    with policy.activate(version=1):
        entity = Versioned("own", "new")
        with pytest.raises(ValueError, match="version"):
            await repo.update(entity)
        assert entity.version == 1
    assert not provider.writes
