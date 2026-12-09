"""Raw-SQL trust boundary: untrusted strings never reach the driver.

``SessionExecutor`` is the only sanctioned raw-SQL path: plain strings
require ``trusted=True`` (for static/internal SQL), ``RawSQL`` carries its
own construction-time trust marker, and parameters must be named
(``:name``) — positional tuples are refused so values cannot drift into
the wrong placeholder. The refusal paths below are the security
invariant; the outbox suites already cover the happy path.
"""

from __future__ import annotations

from typing import Any

import pytest

from quadkit.contracts.data.sql.sql import RawSQL
from quadkit.sql.orm.executor import SessionExecutor


class _FakeResult:
    """Minimal asyncpg/SQLAlchemy result double."""

    def __init__(
        self,
        rows: list[dict[str, Any]] | None = None,
        rowcount: Any = 0,
    ) -> None:
        self._rows = rows or []
        self.rowcount = rowcount
        self.keys_list = list(self._rows[0]) if self._rows else []

    def keys(self) -> list[str]:
        """Return column names."""
        return self.keys_list

    def all(self) -> list[Any]:
        """Return rows (dicts serve both tuple and mapping views here)."""
        return list(self._rows)

    def first(self) -> dict[str, Any] | None:
        """Return the first row, if any."""
        rows = self.all()
        return rows[0] if rows else None

    def mappings(self) -> "_FakeResult":
        """Return self as the SQLAlchemy mappings view."""
        return self


class _FakeSession:
    """Record executed statements; never touch a database."""

    def __init__(self, result: _FakeResult | None = None) -> None:
        self.executed: list[tuple[Any, Any]] = []
        self._result = result or _FakeResult()

    async def execute(self, statement: Any, params: Any = None) -> _FakeResult:
        """Record the statement and return the canned result."""
        self.executed.append((statement, params))
        return self._result


def _executor(
    result: _FakeResult | None = None,
) -> tuple[SessionExecutor, _FakeSession]:
    """Build an executor wired to a recording fake session."""
    session = _FakeSession(result)
    return SessionExecutor(session), session  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_execute_untrusted_string_refused() -> None:
    """Default call with a plain string raises before touching the driver."""
    executor, session = _executor()
    with pytest.raises(ValueError, match="requires trusted=True"):
        await executor.execute("SELECT 1")
    assert session.executed == []


@pytest.mark.asyncio
async def test_execute_trusted_string_runs() -> None:
    """Explicit trusted=True executes static SQL."""
    executor, session = _executor()
    await executor.execute("SELECT 1", trusted=True)
    assert len(session.executed) == 1


@pytest.mark.asyncio
async def test_execute_rawsql_runs_without_flag() -> None:
    """RawSQL carries construction-time trust; no call-site flag needed."""
    executor, session = _executor()
    await executor.fetch_all(RawSQL("SELECT 1", trusted=True))
    assert len(session.executed) == 1


def test_rawsql_construction_requires_trust() -> None:
    """The escape hatch cannot be built from untrusted input by default."""
    with pytest.raises(ValueError, match="requires trusted=True"):
        RawSQL("SELECT 1")


@pytest.mark.asyncio
async def test_execute_non_string_rejected() -> None:
    """Non-string SQL is a TypeError, not a str() coercion."""
    executor, session = _executor()
    with pytest.raises(TypeError, match="must be a str or RawSQL"):
        await executor.execute(123, trusted=True)  # type: ignore[arg-type]
    assert session.executed == []


@pytest.mark.asyncio
async def test_positional_params_rejected() -> None:
    """Tuples are refused so values cannot drift across placeholders."""
    executor, session = _executor()
    with pytest.raises(TypeError, match="named parameters"):
        await executor.execute(
            "SELECT :a", ("x",), trusted=True  # type: ignore[arg-type]
        )
    assert session.executed == []


@pytest.mark.asyncio
async def test_named_params_passed_through() -> None:
    """Named mappings reach the driver as a plain dict."""
    executor, session = _executor()
    await executor.execute("SELECT :a", {"a": 1}, trusted=True)
    assert session.executed[0][1] == {"a": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["execute_with_rowcount", "fetch_all", "fetch_one"])
async def test_all_methods_enforce_trust(method: str) -> None:
    """Every entry point refuses untrusted strings."""
    executor, session = _executor()
    with pytest.raises(ValueError, match="requires trusted=True"):
        await getattr(executor, method)("SELECT 1")
    assert session.executed == []


@pytest.mark.asyncio
@pytest.mark.parametrize("rowcount", [-1, None, "3", 2.5])
async def test_rowcount_must_be_nonnegative_int(rowcount: Any) -> None:
    """Malformed driver counts raise instead of claiming a write."""
    executor, _ = _executor(_FakeResult(rowcount=rowcount))
    with pytest.raises(RuntimeError, match="row count is unavailable"):
        await executor.execute_with_rowcount("DELETE FROM t", trusted=True)


@pytest.mark.asyncio
async def test_rowcount_zero_is_valid() -> None:
    """A zero count is a legitimate outcome, not an error."""
    executor, _ = _executor(_FakeResult(rowcount=0))
    assert await executor.execute_with_rowcount("DELETE FROM t", trusted=True) == 0
