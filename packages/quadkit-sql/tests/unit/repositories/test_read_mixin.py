"""Tests for SQLRepository read mixin: find_by_id, find_many, find_one,
count, exists."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

from quadkit.sql.exceptions import DatabaseError, RepositoryError
from quadkit.sql.providers.base_provider import QueryResult
import quadkit.sql.repositories._read_mixin as read_mixin_module
from quadkit.sql.repositories.base import SQLRepository


class QueryRecordingProvider:
    def __init__(
        self, rows: list[dict[str, Any]] | None = None, success: bool = True
    ) -> None:
        self._rows = rows if rows is not None else []
        self._success = success
        self.queries: list[tuple[str, list[Any] | None]] = []

    def set_rows(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    async def execute_query(self, query: str, params: Any = None) -> QueryResult:
        self.queries.append((query, list(params) if params is not None else None))
        return QueryResult(
            rows=self._rows,
            row_count=len(self._rows),
            execution_time=0.0,
            success=self._success,
            error_message=None if self._success else "boom",
        )


class DictRepo(SQLRepository[dict[str, Any], int]):
    def __init__(self, provider: QueryRecordingProvider, **kw: Any) -> None:
        super().__init__(provider, "users", **kw)

    def _entity_to_dict(self, entity: dict[str, Any]) -> dict[str, Any]:
        return dict(entity)

    def _row_to_entity(self, row: dict[str, Any]) -> dict[str, Any]:
        return dict(row)


def _repo(
    rows: list[dict[str, Any]] | None = None, **kw: Any
) -> tuple[DictRepo, QueryRecordingProvider]:
    p = QueryRecordingProvider(rows)
    return DictRepo(p, **kw), p


class TestFindById:
    async def test_found(self) -> None:
        repo, p = _repo([{"id": 1, "name": "a"}])
        entity = await repo.find_by_id(1)
        assert entity == {"id": 1, "name": "a"}
        query, params = p.queries[0]
        assert 'WHERE "id" = ?' in query
        assert params == [1]

    async def test_not_found_returns_none(self) -> None:
        repo, _ = _repo([])
        assert await repo.find_by_id(99) is None

    async def test_columns_selection(self) -> None:
        repo, p = _repo([{"id": 1}])
        await repo.find_by_id(1, columns=["id", "name"])
        query, _ = p.queries[0]
        assert 'SELECT "id", "name" FROM' in query

    async def test_soft_delete_filter_applied(self) -> None:
        repo, p = _repo([{"id": 1}], soft_delete_enabled=True)
        await repo.find_by_id(1)
        query, _ = p.queries[0]
        assert "AND deleted_at IS NULL" in query

    async def test_soft_delete_filter_disabled_flag(self) -> None:
        repo, p = _repo([{"id": 1}], soft_delete_enabled=True)
        await repo.find_by_id(1, include_deleted=True)
        query, _ = p.queries[0]
        assert "deleted_at" not in query

    async def test_failure_raises(self) -> None:
        repo, provider = _repo()
        provider._success = False
        with pytest.raises(RepositoryError, match="Failed to find entity"):
            await repo.find_by_id(1)

    async def test_db_error_wrapped(self) -> None:
        from quadkit.sql.exceptions import RepositoryError

        repo, p = _repo()

        async def boom(query: str, params: Any = None) -> QueryResult:
            raise DatabaseError("db down")

        p.execute_query = boom  # type: ignore[method-assign]
        with pytest.raises(RepositoryError, match="Failed to find entity"):
            await repo.find_by_id(1)


class TestFindMany:
    async def test_returns_all_rows(self) -> None:
        rows = [{"id": 1}, {"id": 2}, {"id": 3}]
        repo, p = _repo(rows)
        result = await repo.find_many()
        assert len(result) == 3
        query, _ = p.queries[0]
        assert 'SELECT * FROM "users"' in query

    async def test_limit_offset_sort(self) -> None:
        repo, p = _repo([])
        await repo.find_many(limit=10, offset=20, sort_by="id", sort_order="desc")
        query, params = p.queries[0]
        assert 'ORDER BY "id" DESC' in query
        assert "LIMIT ?" in query
        assert "OFFSET ?" in query
        assert params == [10, 20]

    async def test_filters_applied(self) -> None:
        repo, p = _repo([])
        await repo.find_many(status="active")
        query, params = p.queries[0]
        assert "status" in query
        assert params == ["active"]

    async def test_empty_result(self) -> None:
        repo, _ = _repo([])
        assert await repo.find_many() == []

    async def test_failure_logs_only_exception_type(self, monkeypatch) -> None:
        private_fingerprint = "sha256:private-guest-fingerprint-7b2f"
        private_path = "/srv/private/tenant-42/source.db"
        private_message = f"token={private_fingerprint} at {private_path}"
        logger = MagicMock()
        monkeypatch.setattr(read_mixin_module, "logger", logger)
        repo, provider = _repo()

        async def fail_query(query: str, params: Any = None) -> QueryResult:
            raise DatabaseError(private_message)

        provider.execute_query = fail_query  # type: ignore[method-assign]
        with pytest.raises(RepositoryError, match="Failed to find entities"):
            await repo.find_many(guest_fingerprint=private_fingerprint)

        logged = repr(logger.mock_calls)
        assert "DatabaseError" in logged
        assert private_fingerprint not in logged
        assert private_path not in logged
        assert private_message not in logged
        logger.exception.assert_not_called()


class TestFindOne:
    async def test_first_match(self) -> None:
        repo, _ = _repo([{"id": 1}, {"id": 2}])
        result = await repo.find_one(status="x")
        assert result == {"id": 1}

    async def test_none_when_empty(self) -> None:
        repo, _ = _repo([])
        assert await repo.find_one(status="x") is None


class PostgresProvider(QueryRecordingProvider):
    """Recording provider that reports Postgres, so the SQL shape can be pinned."""

    database_type = "postgres"


class TestRowLocking:
    """``lock=True`` renders ``FOR UPDATE`` — where the dialect can express it.

    A caller that reads a row and then writes it back (consume a one-shot
    credit, advance a work item) needs the read to hold the row until the
    transaction ends; without the lock two callers both read the same state and
    both "succeed". SQLite has no row locks and rejects the clause as raw text,
    so the lock is dialect-gated rather than always appended.
    """

    async def test_find_one_locks_on_postgres(self) -> None:
        provider = PostgresProvider([{"id": 1}])
        repo = DictRepo(provider)
        await repo.find_one(lock=True, id=1)
        query, params = provider.queries[0]
        assert query.endswith("FOR UPDATE")
        assert params == [1]

    async def test_find_many_locks_after_limit(self) -> None:
        """``FOR UPDATE`` follows LIMIT/OFFSET; before them it is a syntax error."""
        provider = PostgresProvider([])
        repo = DictRepo(provider)
        await repo.find_many(lock=True, limit=1, offset=0)
        query, _ = provider.queries[0]
        assert query.index("LIMIT") < query.index("FOR UPDATE")

    async def test_sqlite_never_emits_the_clause(self) -> None:
        """The default host is SQLite, which rejects ``FOR UPDATE``."""
        repo, p = _repo([{"id": 1}])
        await repo.find_one(lock=True, id=1)
        query, _ = p.queries[0]
        assert "FOR UPDATE" not in query

    async def test_no_lock_unless_asked(self) -> None:
        provider = PostgresProvider([{"id": 1}])
        repo = DictRepo(provider)
        await repo.find_one(id=1)
        query, _ = provider.queries[0]
        assert "FOR UPDATE" not in query


class TestCount:
    async def test_count_returns_int(self) -> None:
        repo, p = _repo([{"count": 42}])
        assert await repo.count(status="active") == 42
        query, _ = p.queries[0]
        assert "COUNT(*) as count" in query

    async def test_count_zero_when_no_rows(self) -> None:
        repo, _ = _repo([])
        assert await repo.count() == 0

    async def test_count_failure_wrapped(self) -> None:
        from quadkit.sql.exceptions import RepositoryError

        repo, p = _repo()

        async def boom(query: str, params: Any = None) -> QueryResult:
            raise DatabaseError("db down")

        p.execute_query = boom  # type: ignore[method-assign]
        with pytest.raises(RepositoryError, match="Failed to count entities"):
            await repo.count()


class TestExists:
    async def test_exists_true(self) -> None:
        repo, _ = _repo([{"count": 1}])
        assert await repo.exists(email="a@x") is True

    async def test_exists_false_zero_count(self) -> None:
        repo, _ = _repo([{"count": 0}])
        assert await repo.exists(email="nobody@x") is False

    async def test_exists_false_no_rows(self) -> None:
        repo, _ = _repo([])
        assert await repo.exists() is False

    async def test_exists_failure_raises(self) -> None:
        from quadkit.sql.exceptions import RepositoryError

        repo, provider = _repo()
        provider._success = False
        with pytest.raises(RepositoryError, match="Failed to check existence"):
            await repo.exists()

    async def test_exists_db_error_wrapped(self) -> None:
        from quadkit.sql.exceptions import RepositoryError

        repo, p = _repo()

        async def boom(query: str, params: Any = None) -> QueryResult:
            raise DatabaseError("db down")

        p.execute_query = boom  # type: ignore[method-assign]
        with pytest.raises(RepositoryError, match="Failed to check existence"):
            await repo.exists()


@pytest.mark.parametrize("operation", ["find_by_id", "find_one", "find_many", "count"])
@pytest.mark.parametrize("rows", [[], [{"id": 1, "count": 1}]])
async def test_read_failure_result_raises_without_provider_message(
    operation, rows
) -> None:
    """A failed result is never absence, even if it contains rows."""
    repo, provider = _repo(rows)
    provider._success = False
    call = getattr(repo, operation)
    with pytest.raises(RepositoryError) as raised:
        await (call(1) if operation == "find_by_id" else call())
    assert "boom" not in str(raised.value)
    assert raised.value.__cause__ is None


@pytest.mark.parametrize("operation", ["find_by_id", "find_one", "find_many", "count"])
async def test_read_provider_exception_is_wrapped(operation) -> None:
    repo, provider = _repo()

    async def fail_query(query: str, params: Any = None) -> QueryResult:
        raise DatabaseError("provider detail")

    provider.execute_query = fail_query  # type: ignore[method-assign]
    call = getattr(repo, operation)
    with pytest.raises(RepositoryError) as raised:
        await (call(1) if operation == "find_by_id" else call())
    assert "provider detail" not in str(raised.value)
    assert isinstance(raised.value.__cause__, DatabaseError)


@pytest.mark.parametrize("operation", ["find_by_id", "find_one", "find_many", "count"])
async def test_missing_provider_result_is_not_absence(operation) -> None:
    repo, provider = _repo()

    async def missing_query(query: str, params: Any = None) -> Any:
        return None

    provider.execute_query = missing_query  # type: ignore[method-assign]
    call = getattr(repo, operation)
    with pytest.raises(AttributeError):
        await (call(1) if operation == "find_by_id" else call())
