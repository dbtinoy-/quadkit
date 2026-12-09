"""Human responses cannot overwrite workflow control state during resume."""

# ruff: noqa: D103

from copy import deepcopy
from unittest.mock import AsyncMock

import pytest

from quadkit.workflow.graph.engine import WorkflowEngine
from quadkit.workflow.nodes.human_node import HumanNode

pytestmark = pytest.mark.asyncio


class CountingHuman(HumanNode):
    def __init__(self, *, key="answer"):
        super().__init__("ask", output_key="answer", resume_key=key)
        self.calls = 0

    async def execute(self, state):
        self.calls += 1
        return await super().execute(state)


def engine(node, store):
    return WorkflowEngine(
        "approval", {"ask": node}, [], "ask", {"ask": None}, checkpoint_store=store
    )


def snapshot():
    return {
        "input": "request",
        "_workflow_name": "approval",
        "_definition_version": 1,
        "_paused_at": "ask",
        "_history": [],
        "_iteration": 0,
    }


@pytest.mark.parametrize(
    "key",
    [
        "",
        " ",
        "_history",
        "_iteration",
        "_paused_at",
        "_definition_version",
        "_workflow_name",
        "_resumed_from",
        "_checkpoint_id",
        "_custom",
        "\ud800",
        1,
        True,
        [],
    ],
)
async def test_invalid_explicit_key_is_rejected_before_store_or_node(key):
    store = type("Store", (), {})()
    store.load = AsyncMock(return_value=snapshot())
    node = CountingHuman()
    with pytest.raises(ValueError, match="response key"):
        await engine(node, store).resume("id", "yes", response_key=key)
    store.load.assert_not_awaited()
    assert node.calls == 0


@pytest.mark.parametrize(
    "key", ["", " ", "_history", "_iteration", "_hidden", "\ud800", 1, False]
)
async def test_invalid_node_resume_key_is_rejected_after_load_before_effects(key):
    store = type("Store", (), {})()
    stored = snapshot()
    store.load = AsyncMock(return_value=stored)
    node = CountingHuman(key=key)
    with pytest.raises(ValueError, match="response key"):
        await engine(node, store).resume("id", "yes")
    store.load.assert_awaited_once_with("id")
    assert stored == snapshot()
    assert node.calls == 0


@pytest.mark.parametrize("response", [None, True, 1, [], {}, "\ud800"])
async def test_invalid_human_response_rejected_before_store(response):
    store = type("Store", (), {})()
    store.load = AsyncMock(return_value=snapshot())
    node = CountingHuman()
    with pytest.raises(ValueError, match="human response"):
        await engine(node, store).resume("id", response)
    store.load.assert_not_awaited()
    assert node.calls == 0


async def test_valid_public_key_resumes_without_mutating_snapshot():
    old = snapshot()
    stored = deepcopy(old)
    store = type("Store", (), {})()
    store.load = AsyncMock(return_value=stored)
    node = CountingHuman()
    result = await engine(node, store).resume("id", "approved")
    assert result.is_ok()
    state = result.unwrap().final_state
    assert state["answer"] == "approved"
    assert state["_iteration"] == 1
    assert len(state["_history"]) == 1
    assert stored == old
    assert node.calls == 1
