"""Task-chain persistence failures must not be treated as handler failures."""

from __future__ import annotations

import traceback
from unittest.mock import AsyncMock

import pytest

from quadkit.contracts.data import QueryResult
from quadkit.tasks.workflows.core import (
    StepResult,
    TaskChain,
    TaskStep,
    WorkflowResult,
    WorkflowStatus,
)
from quadkit.tasks.workflows.state import (
    DatabaseWorkflowStateStore,
    InMemoryWorkflowStateStore,
)


def _failure() -> QueryResult:
    return QueryResult(
        rows=[],
        row_count=0,
        execution_time=0,
        success=False,
        error_message="PRIVATE_SQL_SENTINEL",
    )


def _success() -> QueryResult:
    return QueryResult(rows=[], row_count=0, execution_time=0, success=True)


@pytest.mark.parametrize("operation", ["init", "save", "load", "list", "delete"])
async def test_database_store_rejects_failed_query_results(operation: str) -> None:
    """Failures cannot be treated as initialized, saved, empty, or deleted."""
    from unittest.mock import MagicMock

    db = MagicMock()
    db.execute = AsyncMock(return_value=_success())
    db.execute_query = AsyncMock(return_value=_success())
    store = DatabaseWorkflowStateStore(db)
    if operation == "init":
        db.execute.return_value = _failure()
    else:
        await store._ensure_table()
        if operation in {"save", "delete"}:
            db.execute.return_value = _failure()
        else:
            db.execute_query.return_value = _failure()
    if operation in {"init", "save"}:
        pending = store.save_state("id", WorkflowResult("id", WorkflowStatus.RUNNING))
    elif operation == "load":
        pending = store.load_state("id")
    elif operation == "list":
        pending = store.list_active()
    else:
        pending = store.delete_state("id")
    with pytest.raises(
        RuntimeError, match="Workflow database operation failed"
    ) as caught:
        await pending
    assert "PRIVATE_SQL_SENTINEL" not in "".join(
        traceback.format_exception(caught.value)
    )
    if operation == "init":
        assert not store._initialised


async def test_memory_checkpoint_is_isolated_from_live_and_loaded_values() -> None:
    """Stored snapshots do not advance when a caller mutates a prior result."""
    store = InMemoryWorkflowStateStore()
    result = WorkflowResult(
        "id", WorkflowStatus.RUNNING, [StepResult("one", True, data={"nested": [1]})]
    )
    await store.save_state("id", result)
    result.steps[0].data["nested"].append(2)
    result.steps.append(StepResult("two", True))
    loaded = await store.load_state("id")
    assert loaded is not None
    assert len(loaded.steps) == 1
    assert loaded.steps[0].data == {"nested": [1]}
    loaded.steps[0].data["nested"].append(3)
    again = await store.load_state("id")
    assert again is not None
    assert again.steps[0].data == {"nested": [1]}


@pytest.mark.parametrize("stop_on_error", [False, True])
async def test_checkpoint_failure_stops_chain_without_handler_recovery(
    stop_on_error: bool,
) -> None:
    """A failed save cannot call on_error or execute the next step."""
    store = InMemoryWorkflowStateStore()
    store.save_state = AsyncMock(side_effect=OSError("PRIVATE_STORE_SENTINEL"))
    first = AsyncMock(return_value="done")
    second = AsyncMock(return_value="later")
    on_error = AsyncMock()
    chain = TaskChain(
        [TaskStep("first", first, on_error=on_error), TaskStep("second", second)],
        state_store=store,
        workflow_id="id",
        stop_on_error=stop_on_error,
    )
    outcome = await chain.execute("input")
    assert outcome.is_err()
    assert "PRIVATE_STORE_SENTINEL" not in str(outcome.unwrap_err())
    first.assert_awaited_once_with("input")
    second.assert_not_awaited()
    on_error.assert_not_awaited()
    assert store.save_state.await_count == 1


async def test_failed_checkpoint_load_returns_error_before_handler() -> None:
    """A failed load cannot look like a fresh workflow."""
    store = InMemoryWorkflowStateStore()
    store.load_state = AsyncMock(side_effect=OSError("PRIVATE_STORE_SENTINEL"))
    handler = AsyncMock()
    outcome = await TaskChain(
        [TaskStep("first", handler)], state_store=store, workflow_id="id"
    ).execute()
    assert outcome.is_err()
    assert "PRIVATE_STORE_SENTINEL" not in str(outcome.unwrap_err())
    handler.assert_not_awaited()


@pytest.mark.parametrize("names", [["a", "a"], ["", "a"], [" ", "a"]])
def test_chain_rejects_ambiguous_step_names(names: list[str]) -> None:
    """Unique nonblank names are required to identify checkpointed steps."""
    with pytest.raises(ValueError, match="nonempty and unique"):
        TaskChain([TaskStep(name, AsyncMock()) for name in names])


@pytest.mark.parametrize(
    ("saved_id", "steps"),
    [
        ("other", [StepResult("first", True)]),
        ("id", [StepResult("second", True)]),
        ("id", [StepResult("first", True), StepResult("first", True)]),
        ("id", [StepResult("unknown", False)]),
    ],
)
async def test_unsafe_checkpoint_is_rejected_without_running_steps(
    saved_id: str, steps: list[StepResult]
) -> None:
    """Mismatched identities and non-prefix histories cannot seed incorrect input."""
    store = InMemoryWorkflowStateStore()
    await store.save_state(
        "id", WorkflowResult(saved_id, WorkflowStatus.RUNNING, steps)
    )
    handler = AsyncMock()
    result = await TaskChain(
        [TaskStep("first", handler), TaskStep("second", handler)],
        state_store=store,
        workflow_id="id",
    ).execute()
    assert result.is_err()
    handler.assert_not_awaited()
