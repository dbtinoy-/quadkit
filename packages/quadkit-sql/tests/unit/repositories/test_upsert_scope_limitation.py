"""Upsert scope limitation: pinned as documented behavior, not an oversight.

``upsert`` deliberately does not enforce the configured tenant or RLS
scope (see ``docs/COMPATIBILITY_NOTES.md`` and the method docstring).
These tests *demonstrate* that limitation against a recording provider
so a future change in either direction — silently adding scope checks
or silently reordering the write — fails loudly and forces the docs to
be revisited. Do not use upsert for protected writes without separately
reviewed enforcement.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from quadkit.sql.context import TENANT_ID, create_db_context
from quadkit.sql.providers.base_provider import QueryResult
from quadkit.sql.repositories.base import SQLRepository


class _RecordingProvider:
    """Fake provider recording raw queries."""

    def __init__(self) -> None:
        self.queries: list[tuple[str, list[Any]]] = []

    async def execute_query(
        self, query: str, params: Any = None
    ) -> QueryResult:
        """Record the query and report success."""
        self.queries.append((query, list(params or [])))
        return QueryResult(rows=[], row_count=1, execution_time=0.0, success=True)


class _DocRepo(SQLRepository[dict[str, Any], int]):
    def __init__(self, provider: Any, **kw: Any) -> None:
        super().__init__(provider, "docs", **kw)

    def _entity_to_dict(self, entity: dict[str, Any]) -> dict[str, Any]:
        return dict(entity)

    def _row_to_entity(self, row: dict[str, Any]) -> dict[str, Any]:
        return dict(row)


@pytest.mark.asyncio
async def test_upsert_ignores_tenant_scope_by_design() -> None:
    """A cross-tenant upsert succeeds with no tenant predicate emitted."""
    db_ctx = create_db_context()
    token = db_ctx.set(TENANT_ID, "tenant-abc")
    try:
        provider = _RecordingProvider()
        repo = _DocRepo(provider, multi_tenant=True, db_ctx=db_ctx)  # type: ignore[arg-type]
        # No TenantScopingError: upsert does not check scope (documented).
        await repo.upsert({"id": 1, "title": "x", "tenant_id": "tenant-evil"})
    finally:
        db_ctx.reset(TENANT_ID, token)
    assert len(provider.queries) == 1
    sql, params = provider.queries[0]
    assert "tenant_id" not in sql.lower() or "tenant-evil" in params
    # The evil tenant value flows into the write untouched.
    assert "tenant-evil" in params


@pytest.mark.asyncio
async def test_upsert_emits_conflict_sql_without_scope_predicate() -> None:
    """The ON CONFLICT statement carries no WHERE/scope filtering."""
    provider = _RecordingProvider()
    repo = _DocRepo(provider)  # type: ignore[arg-type]
    await repo.upsert({"id": 1, "title": "x"})
    sql, _ = provider.queries[0]
    assert "ON CONFLICT" in sql
    assert "WHERE" not in sql.upper()
