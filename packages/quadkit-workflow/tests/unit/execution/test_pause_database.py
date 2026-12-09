"""Unit tests for DatabasePauseCheckpointStore."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.contracts.data.sql.database import (
    DatabaseProviderProtocol,
    DeleteResult,
    QueryResult,
)
from quadkit.workflow.execution.pause_database import (
    DEFAULT_PAUSE_TABLE,
    DatabasePauseCheckpointStore,
)


def _query_result(rows: list[dict[str, object]]) -> QueryResult:
    return QueryResult(
        rows=rows,
        row_count=len(rows),
        execution_time=0.0,
        success=True,
    )


def _delete_result(affected_rows: int) -> DeleteResult:
    return DeleteResult(
        affected_rows=affected_rows,
        execution_time=0.0,
        success=True,
    )


@pytest.fixture
def provider() -> MagicMock:
    p = MagicMock(spec=DatabaseProviderProtocol)
    p.name = "sqlite"
    p.execute = AsyncMock(
        side_effect=lambda sql, *_args: (
            _query_result([])
            if sql.startswith("CREATE")
            else QueryResult(rows=[], row_count=1, execution_time=0.0, success=True)
        )
    )
    p.execute_query = AsyncMock(return_value=_query_result([]))
    p.execute_delete = AsyncMock(return_value=_delete_result(1))
    return p


@pytest.fixture
def store(provider: MagicMock) -> DatabasePauseCheckpointStore:
    return DatabasePauseCheckpointStore(provider)


class TestDatabasePauseCheckpointStoreSchema:
    def test_default_table_name(self, store: DatabasePauseCheckpointStore) -> None:
        assert store.table_name == DEFAULT_PAUSE_TABLE

    def test_invalid_table_name_is_refused(self, provider: MagicMock) -> None:
        with pytest.raises(ValueError, match="Invalid table name"):
            DatabasePauseCheckpointStore(provider, table_name="drop; table")

    @pytest.mark.asyncio
    async def test_schema_is_created_once(
        self, provider: MagicMock, store: DatabasePauseCheckpointStore
    ) -> None:
        await store.load("missing")
        await store.load("missing")
        ddl_calls = [
            call.args[0]
            for call in provider.execute.await_args_list
            if "CREATE TABLE" in call.args[0]
        ]
        assert len(ddl_calls) == 1
        assert DEFAULT_PAUSE_TABLE in ddl_calls[0]


class TestDatabasePauseCheckpointStoreSave:
    @pytest.mark.asyncio
    async def test_save_returns_generated_identifier(
        self, provider: MagicMock, store: DatabasePauseCheckpointStore
    ) -> None:
        checkpoint_id = await store.save({"input": "refund", "_paused_at": "ask"})
        assert isinstance(checkpoint_id, str)
        assert checkpoint_id

    @pytest.mark.asyncio
    async def test_save_persists_state_json_and_version(
        self, provider: MagicMock, store: DatabasePauseCheckpointStore
    ) -> None:
        checkpoint_id = await store.save(
            {"input": "refund", "_paused_at": "ask", "_definition_version": 3}
        )
        insert_calls = [
            call
            for call in provider.execute.await_args_list
            if "INSERT INTO" in call.args[0]
        ]
        assert len(insert_calls) == 1
        params = insert_calls[0].args[1]
        assert params[0] == checkpoint_id
        assert params[1] == 3
        assert '"input":"refund"' in params[2]

    @pytest.mark.asyncio
    async def test_save_accepts_explicit_identifier(
        self, store: DatabasePauseCheckpointStore
    ) -> None:
        assert await store.save({"input": "x"}, checkpoint_id="cp-1") == "cp-1"

    @pytest.mark.asyncio
    async def test_save_without_version_stores_null(
        self, provider: MagicMock, store: DatabasePauseCheckpointStore
    ) -> None:
        await store.save({"input": "x"})
        insert_call = next(
            call
            for call in provider.execute.await_args_list
            if "INSERT INTO" in call.args[0]
        )
        assert insert_call.args[1][1] is None

    @pytest.mark.asyncio
    async def test_unserialisable_state_is_refused(
        self, store: DatabasePauseCheckpointStore
    ) -> None:
        circular: dict[str, object] = {"input": "x"}
        circular["self"] = circular
        with pytest.raises(ValueError, match="strict JSON"):
            await store.save(circular)

    @pytest.mark.asyncio
    async def test_upsert_sql_is_used(
        self, provider: MagicMock, store: DatabasePauseCheckpointStore
    ) -> None:
        await store.save({"input": "x"})
        insert_sql = next(
            call.args[0]
            for call in provider.execute.await_args_list
            if "INSERT INTO" in call.args[0]
        )
        assert "ON CONFLICT (checkpoint_id) DO UPDATE" in insert_sql


class TestDatabasePauseCheckpointStoreLoad:
    @pytest.mark.asyncio
    async def test_load_returns_none_when_missing(
        self, store: DatabasePauseCheckpointStore
    ) -> None:
        assert await store.load("missing") is None

    @pytest.mark.asyncio
    async def test_load_returns_state(
        self,
        provider: MagicMock,
        store: DatabasePauseCheckpointStore,
    ) -> None:
        provider.execute_query = AsyncMock(
            return_value=_query_result(
                [
                    {
                        "checkpoint_id": "cp-1",
                        "state_json": '{"input": "go", "_paused_at": "ask"}',
                    }
                ]
            )
        )
        loaded = await store.load("cp-1")
        assert loaded == {"input": "go", "_paused_at": "ask"}
        query_call = provider.execute_query.await_args_list[0]
        assert query_call.args[1] == ["cp-1"]

    @pytest.mark.asyncio
    async def test_load_returns_none_for_non_object_payload(
        self,
        provider: MagicMock,
        store: DatabasePauseCheckpointStore,
    ) -> None:
        provider.execute_query = AsyncMock(
            return_value=_query_result(
                [{"checkpoint_id": "cp-1", "state_json": "[1, 2, 3]"}]
            )
        )
        with pytest.raises(RuntimeError, match="Invalid pause checkpoint"):
            await store.load("cp-1")


class TestDatabasePauseCheckpointStoreDelete:
    @pytest.mark.asyncio
    async def test_delete_reports_removed_row(
        self, provider: MagicMock, store: DatabasePauseCheckpointStore
    ) -> None:
        provider.execute_delete = AsyncMock(return_value=_delete_result(1))
        assert await store.delete("cp-1") is True
        delete_call = provider.execute_delete.await_args_list[0]
        assert delete_call.args[0] == DEFAULT_PAUSE_TABLE
        assert delete_call.args[2] == ["cp-1"]

    @pytest.mark.asyncio
    async def test_delete_reports_missing_row(
        self, provider: MagicMock, store: DatabasePauseCheckpointStore
    ) -> None:
        provider.execute_delete = AsyncMock(return_value=_delete_result(0))
        assert await store.delete("cp-1") is False


def test_custom_table_name_is_used(provider: MagicMock) -> None:
    store = DatabasePauseCheckpointStore(provider, table_name="workflow_checkpoints")
    assert store.table_name == "workflow_checkpoints"


def test_postgres_placeholders_are_translated(provider: MagicMock) -> None:
    provider.name = "postgres"
    store = DatabasePauseCheckpointStore(provider)
    sql: Any = store._sql("SELECT 1 WHERE a = ?")
    assert sql == "SELECT 1 WHERE a = $1"
