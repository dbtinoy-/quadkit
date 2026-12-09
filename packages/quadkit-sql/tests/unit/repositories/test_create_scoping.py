"""Application-level create scoping on synthetic data."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from quadkit.sql.context import TENANT_ID, create_db_context
from quadkit.sql.exceptions import TenantScopingError
from quadkit.sql.repositories.base import SQLRepository
from quadkit.sql.row_level_security import (
    NoSecurityPolicyError,
    RowLevelSecurityPolicy,
    ScopeColumn,
)


class Repo(SQLRepository[dict[str, Any], str]):
    def _entity_to_dict(self, entity: dict[str, Any]) -> dict[str, Any]:
        return dict(entity)

    def _row_to_entity(self, row: dict[str, Any]) -> dict[str, Any]:
        return dict(row)


def _provider() -> Any:
    return SimpleNamespace(
        get_table_columns=AsyncMock(
            return_value=[
                {"name": name} for name in ("id", "tenant_id", "owner", "site")
            ]
        ),
        execute_insert=AsyncMock(
            return_value=SimpleNamespace(success=True, inserted_id=None)
        ),
    )


async def test_create_requires_scope_and_matching_values() -> None:
    provider = _provider()
    policy = RowLevelSecurityPolicy(columns=[ScopeColumn("owner"), ScopeColumn("site")])
    repo = Repo(provider, "fixture", rls_policy=policy)
    with pytest.raises(NoSecurityPolicyError):
        await repo.create({"id": "1", "owner": "alice", "site": "north"})
    with policy.activate(owner="alice", site="north"):
        for entity in (
            {"id": "1", "owner": "bob", "site": "north"},
            {"id": "1", "owner": "alice", "site": "south"},
            {"id": "1", "owner": "alice"},
            {"id": "1", "owner": None, "site": "north"},
        ):
            with pytest.raises(ValueError, match="rejected by row-level security"):
                await repo.create(entity)
        provider.execute_insert.assert_not_awaited()
        entity = {"id": "1", "owner": "alice", "site": "north"}
        assert await repo.create(entity) == entity
        assert provider.execute_insert.await_args.args[1] == entity


async def test_admin_bypass_is_explicit_and_does_not_bypass_tenant() -> None:
    provider = _provider()
    policy = RowLevelSecurityPolicy(columns=[ScopeColumn("owner")])
    context = create_db_context()
    repo = Repo(
        provider, "fixture", multi_tenant=True, db_ctx=context, rls_policy=policy
    )
    async with repo.with_admin_scope("synthetic test"):
        with pytest.raises(TenantScopingError):
            await repo.create({"id": "1", "owner": "bob"})
        context.set(TENANT_ID, "a")
        await repo.create({"id": "1", "owner": "bob"})
        assert provider.execute_insert.await_args.args[1]["tenant_id"] == "a"
        await repo.create({"id": "2"})
        assert "owner" not in provider.execute_insert.await_args.args[1]


async def test_backfilled_tenant_must_also_match_rls() -> None:
    provider = _provider()
    context = create_db_context()
    context.set(TENANT_ID, "a")
    policy = RowLevelSecurityPolicy(columns=[ScopeColumn("tenant_id")])
    repo = Repo(
        provider, "fixture", multi_tenant=True, db_ctx=context, rls_policy=policy
    )
    with policy.activate(tenant_id="b"):
        with pytest.raises(ValueError, match="does not match"):
            await repo.create({"id": "1"})
        provider.execute_insert.assert_not_awaited()
    with policy.activate(tenant_id="a"):
        await repo.create({"id": "1"})
        assert provider.execute_insert.await_args.args[1]["tenant_id"] == "a"


@pytest.mark.parametrize("tenant", [None, ""])
async def test_missing_or_empty_tenant_rejected(tenant: str | None) -> None:
    provider = _provider()
    context = create_db_context()
    if tenant is not None:
        context.set(TENANT_ID, tenant)
    repo = Repo(provider, "fixture", multi_tenant=True, db_ctx=context)
    with pytest.raises(TenantScopingError):
        await repo.create({"id": "1"})
    provider.execute_insert.assert_not_awaited()


async def test_read_only_scope_fields_cannot_be_removed_from_insert() -> None:
    provider = _provider()
    context = create_db_context()
    context.set(TENANT_ID, "a")
    policy = RowLevelSecurityPolicy(columns=[ScopeColumn("owner")])
    repo = Repo(
        provider, "fixture", multi_tenant=True, db_ctx=context, rls_policy=policy
    )
    with policy.activate(owner="alice"):
        repo.read_only_fields = ["tenant_id"]
        with pytest.raises(TenantScopingError):
            await repo.create({"id": "1", "owner": "alice"})
        repo.read_only_fields = ["owner"]
        with pytest.raises(ValueError, match="owner"):
            await repo.create({"id": "1", "owner": "alice"})
    provider.execute_insert.assert_not_awaited()


async def test_no_scope_configuration_is_unchanged() -> None:
    provider = _provider()
    repo = Repo(provider, "fixture")
    await repo.create({"id": "1"})
    provider.execute_insert.assert_awaited_once()


async def test_create_checks_case_aliases_of_scope_columns() -> None:
    provider = _provider()
    context = create_db_context()
    context.set(TENANT_ID, "a")
    policy = RowLevelSecurityPolicy(columns=[ScopeColumn("owner")])
    repo = Repo(
        provider, "fixture", multi_tenant=True, db_ctx=context, rls_policy=policy
    )
    with policy.activate(owner="alice"):
        with pytest.raises(TenantScopingError, match="INSERT"):
            await repo.create({"id": "1", "TENANT_ID": "b", "owner": "alice"})
        with pytest.raises(ValueError, match=r"INSERT.*owner"):
            await repo.create({"id": "1", "OWNER": "bob", "owner": "alice"})
        provider.execute_insert.assert_not_awaited()
    async with repo.with_admin_scope("synthetic test"):
        with pytest.raises(TenantScopingError, match="INSERT"):
            await repo.create({"id": "1", "TENANT_ID": "b"})
        provider.execute_insert.assert_not_awaited()
