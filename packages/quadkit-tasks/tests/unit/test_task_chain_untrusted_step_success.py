"""Resume must not treat malformed successful flags as completed effects."""

from unittest.mock import AsyncMock

import pytest

from quadkit.tasks.workflows.core import (
    StepResult,
    TaskChain,
    TaskStep,
    WorkflowResult,
    WorkflowStatus,
)
from quadkit.tasks.workflows.state import InMemoryWorkflowStateStore


@pytest.mark.asyncio
@pytest.mark.parametrize("success", ["false", 1, 0, None, [], {}])
async def test_malformed_step_flag_fails_closed_before_any_handler(success):
    """Truthy and falsey non-booleans cannot change which handlers run."""
    store = InMemoryWorkflowStateStore()
    await store.save_state(
        "id",
        WorkflowResult(
            "id", WorkflowStatus.RUNNING, [StepResult("first", success, data="corrupt")]
        ),
    )
    first, second = AsyncMock(), AsyncMock()
    result = await TaskChain(
        [TaskStep("first", first), TaskStep("second", second)],
        state_store=store,
        workflow_id="id",
    ).execute("input")
    assert result.is_err()
    first.assert_not_awaited()
    second.assert_not_awaited()
