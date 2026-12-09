"""Specification query result handling for SQLRepository."""

from __future__ import annotations

from typing import Any

import pytest

from quadkit.sql.exceptions import QueryError, RepositoryError
from quadkit.sql.providers.base_provider import QueryResult
from quadkit.sql.repositories.base import SQLRepository
from quadkit.sql.specification import FieldEquals


class FakeProvider:
    def __init__(
        self, rows: list[dict[str, Any]] | None = None, success: bool = True
    ) -> None:
        self.rows = rows or []
        self.success = success

    async def execute_query(self, query: str, params: Any = None) -> QueryResult:
        return QueryResult(
            self.rows, len(self.rows), 0.0, self.success, error_message="boom"
        )


class DictRepo(SQLRepository[dict[str, Any], int]):
    def _entity_to_dict(self, entity: dict[str, Any]) -> dict[str, Any]:
        return dict(entity)

    def _row_to_entity(self, row: dict[str, Any]) -> dict[str, Any]:
        return dict(row)


def _repo() -> tuple[DictRepo, FakeProvider]:
    provider = FakeProvider()
    return DictRepo(provider, "users"), provider


@pytest.mark.parametrize("operation", ["find_by_spec", "count_by_spec"])
@pytest.mark.parametrize("rows", [[], [{"id": 1, "count": 1}]])
async def test_spec_failure_result_raises_without_provider_details(
    operation, rows
) -> None:
    repo, _ = _repo()
    repo.provider = FakeProvider(rows=rows, success=False)
    with pytest.raises(RepositoryError) as raised:
        await getattr(repo, operation)(FieldEquals("x", 1))
    assert "boom" not in str(raised.value)
    assert raised.value.__cause__ is None


@pytest.mark.parametrize("operation", ["find_by_spec", "count_by_spec"])
async def test_spec_provider_exception_retains_cause(operation) -> None:
    repo, provider = _repo()

    async def fail_query(query: str, params: Any = None) -> QueryResult:
        raise QueryError("private provider detail")

    provider.execute_query = fail_query  # type: ignore[method-assign]
    with pytest.raises(RepositoryError) as raised:
        await getattr(repo, operation)(FieldEquals("x", 1))
    assert "private provider detail" not in str(raised.value)
    assert isinstance(raised.value.__cause__, QueryError)


@pytest.mark.parametrize("operation", ["find_by_spec", "count_by_spec"])
async def test_spec_missing_provider_result_is_not_absence(operation) -> None:
    repo, provider = _repo()

    async def missing_query(query: str, params: Any = None) -> Any:
        return None

    provider.execute_query = missing_query  # type: ignore[method-assign]
    with pytest.raises(AttributeError):
        await getattr(repo, operation)(FieldEquals("x", 1))
