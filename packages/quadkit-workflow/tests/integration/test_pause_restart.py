"""The A3-pre restart proof: pause → fresh engine + SQLite file → resume.

No network, no external service: the store runs against a real SQLite file so
the checkpoint genuinely leaves the process's memory, and the second engine is a
separate instance built the same way an application restart would build it.
"""

from __future__ import annotations

from pathlib import Path
import sqlite3
from typing import Any

import pytest

from quadkit.contracts.data.sql.database import (
    DeleteResult,
    QueryResult,
)
from quadkit.workflow.exceptions import (
    HumanInputRequiredError,
    WorkflowVersionMismatchError,
)
from quadkit.workflow.execution.pause_database import DatabasePauseCheckpointStore
from quadkit.workflow.graph.builder import WorkflowBuilder
from quadkit.workflow.graph.engine import WorkflowEngine
from quadkit.workflow.graph.node import AbstractWorkflowNode, NodeType
from quadkit.workflow.nodes.human_node import HumanNode

pytestmark = [pytest.mark.integration]


class _SQLiteFileProvider:
    """Minimal file-backed SQLite provider (the subset the store uses)."""

    name = "sqlite"

    def __init__(self, path: Path) -> None:
        self._path = path
        self._conn: sqlite3.Connection | None = None

    def _connection(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = sqlite3.connect(self._path)
            self._conn.row_factory = sqlite3.Row
        return self._conn

    async def execute(self, sql: str, params: Any = None) -> QueryResult:
        conn = self._connection()
        cursor = conn.execute(sql, list(params or []))
        conn.commit()
        return QueryResult(
            rows=[], row_count=max(0, cursor.rowcount), execution_time=0.0, success=True
        )

    async def execute_query(
        self, sql: str, params: Any = None, **kwargs: Any
    ) -> QueryResult:
        cursor = self._connection().execute(sql, list(params or []))
        rows = [dict(row) for row in cursor.fetchall()]
        return QueryResult(
            rows=rows, row_count=len(rows), execution_time=0.0, success=True
        )

    async def execute_delete(
        self,
        table: str,
        where_clause: str,
        where_params: list[Any] | None = None,
        **kwargs: Any,
    ) -> DeleteResult:
        conn = self._connection()
        cursor = conn.execute(
            f"DELETE FROM {table} WHERE {where_clause}",  # noqa: S608 — test double
            list(where_params or []),
        )
        conn.commit()
        return DeleteResult(
            affected_rows=cursor.rowcount, execution_time=0.0, success=True
        )

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None


class _LookupNode(AbstractWorkflowNode):
    """Records every execution so a re-run would be visible."""

    def __init__(self, name: str = "lookup") -> None:
        super().__init__(name, NodeType.CUSTOM)
        self.calls = 0

    async def execute(self, state: dict[str, Any]) -> dict[str, Any]:
        self.calls += 1
        return {"output": f"order:{self.calls}", "lookups": self.calls}


class _CreditNode(AbstractWorkflowNode):
    """Terminal step — only reachable after the approval."""

    async def execute(self, state: dict[str, Any]) -> dict[str, Any]:
        return {
            "credited": True,
            "output": f"credited after {state.get('human_response')!r}",
        }


def _build_engine(
    lookup: AbstractWorkflowNode,
    store: DatabasePauseCheckpointStore,
    *,
    version: int = 1,
) -> WorkflowEngine:
    """lookup → approval (human) → credit — the A3 three-step shape."""
    return (
        WorkflowBuilder("refund", version=version, checkpoint_store=store)
        .add_node("lookup", node=lookup)
        .add_node(
            "approval",
            node=HumanNode("approval", prompt="Approve refund for {input}?"),
        )
        .add_node("credit", node=_CreditNode("credit"))
        .add_edge("lookup", "approval")
        .add_edge("approval", "credit")
        .set_entry("lookup")
        .set_terminal("credit")
        .build()
    )


def _row_count(path: Path, table: str) -> int:
    conn = sqlite3.connect(path)
    try:
        return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])  # noqa: S608 — fixed test table
    finally:
        conn.close()


class TestPauseSurvivesRestart:
    @pytest.mark.asyncio
    async def test_pause_then_fresh_engine_resumes_from_the_sqlite_file(
        self, tmp_path: Path
    ) -> None:
        db_path = tmp_path / "workflow.sqlite"

        # --- first process: run to the approval, persist, stop -------------
        provider_before = _SQLiteFileProvider(db_path)
        store_before = DatabasePauseCheckpointStore(provider_before)
        lookup_before = _LookupNode()
        engine_before = _build_engine(lookup_before, store_before)

        with pytest.raises(HumanInputRequiredError) as exc_info:
            await engine_before.execute("order 42")

        checkpoint_id = exc_info.value.checkpoint_id
        assert checkpoint_id is not None
        assert exc_info.value.prompt == "Approve refund for order 42?"
        provider_before.close()
        del engine_before, store_before, provider_before, lookup_before

        # The pause is on disk, not in the dead process's memory.
        assert _row_count(db_path, "workflow_pause_checkpoints") == 1

        # --- second process: fresh engine, store reopened from the file ----
        provider_after = _SQLiteFileProvider(db_path)
        store_after = DatabasePauseCheckpointStore(provider_after)
        lookup_after = _LookupNode()
        engine_after = _build_engine(lookup_after, store_after)

        result = await engine_after.resume(checkpoint_id, "approved")

        assert result.is_ok()
        final_state = result.unwrap().final_state
        assert final_state["human_response"] == "approved"
        assert final_state["credited"] is True
        assert result.unwrap().terminated_at == "credit"
        # The lookup ran once — the restart resumed at the approval.
        assert lookup_after.calls == 0
        assert final_state["lookups"] == 1
        assert [entry[0] for entry in final_state["_history"]] == [
            "lookup",
            "approval",
            "credit",
        ]
        provider_after.close()

    @pytest.mark.asyncio
    async def test_restart_still_refuses_a_changed_definition(
        self, tmp_path: Path
    ) -> None:
        db_path = tmp_path / "workflow.sqlite"

        provider_before = _SQLiteFileProvider(db_path)
        store_before = DatabasePauseCheckpointStore(provider_before)
        engine_before = _build_engine(_LookupNode(), store_before, version=1)
        with pytest.raises(HumanInputRequiredError) as exc_info:
            await engine_before.execute("order 42")
        checkpoint_id = exc_info.value.checkpoint_id or ""
        provider_before.close()

        provider_after = _SQLiteFileProvider(db_path)
        store_after = DatabasePauseCheckpointStore(provider_after)
        engine_after = _build_engine(_LookupNode(), store_after, version=2)

        with pytest.raises(WorkflowVersionMismatchError):
            await engine_after.resume(checkpoint_id, "approved")
        provider_after.close()
