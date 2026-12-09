"""A corrupt persisted flag must not skip a real task step."""

from unittest.mock import AsyncMock

import pytest

import quadkit.serialization as json
from quadkit.tasks.workflows.core import (
    TaskChain,
    TaskStep,
    WorkflowResult,
    WorkflowStatus,
)
from quadkit.tasks.workflows.state import DatabaseWorkflowStateStore


@pytest.mark.integration
@pytest.mark.asyncio
async def test_sqlite_corrupt_boolean_cannot_skip_step(tmp_path):
    """A string flag fails before either handler can execute."""
    pytest.importorskip("aiosqlite")
    pytest.importorskip("sqlalchemy")
    from quadkit.sql.providers.sqlite_provider import SQLiteProvider

    db = SQLiteProvider(str(tmp_path / "state.sqlite"))
    await db.connect()
    try:
        store = DatabaseWorkflowStateStore(db)
        await store.save_state("id", WorkflowResult("id", WorkflowStatus.RUNNING))
        payload = json.dumps(
            {
                "workflow_id": "id",
                "status": "running",
                "steps": [{"step_name": "first", "success": "false", "data": "bad"}],
            }
        )
        payload = payload.decode()
        changed = await db.execute(
            "UPDATE workflow_states SET state_json = ? WHERE workflow_id = ?",
            [payload, "id"],
        )
        assert changed.success
        with pytest.raises(ValueError, match="invalid step success"):
            await store.load_state("id")
        with pytest.raises(ValueError, match="invalid step success"):
            await store.list_active()
        first, second = AsyncMock(), AsyncMock()
        result = await TaskChain(
            [TaskStep("first", first), TaskStep("second", second)],
            state_store=store,
            workflow_id="id",
        ).execute("input")
        assert result.is_err()
        first.assert_not_awaited()
        second.assert_not_awaited()
    finally:
        await db.disconnect()
