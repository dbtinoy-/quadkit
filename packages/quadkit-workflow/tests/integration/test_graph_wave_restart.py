"""A wave join can precede an independently durable single-node pause."""

import pytest

from quadkit.sql.providers.sqlite_provider import SQLiteProvider
from quadkit.workflow.config import GraphConfig
from quadkit.workflow.exceptions import HumanInputRequiredError
from quadkit.workflow.execution.pause_database import DatabasePauseCheckpointStore
from quadkit.workflow.graph.edge import WorkflowEdge
from quadkit.workflow.graph.engine import WorkflowEngine
from quadkit.workflow.graph.node import AbstractWorkflowNode
from quadkit.workflow.nodes.human_node import HumanNode

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


class CountingNode(AbstractWorkflowNode):
    def __init__(self, name):
        super().__init__(name)
        self.calls = 0

    async def execute(self, state):
        self.calls += 1
        return {self.name: self.calls}


def engine(store, nodes):
    return WorkflowEngine(
        name="wave-restart",
        nodes={**nodes, "ask": HumanNode("ask", prompt="Proceed?")},
        edges=[
            WorkflowEdge("start", "a"),
            WorkflowEdge("start", "b"),
            WorkflowEdge("a", "ask"),
            WorkflowEdge("b", "ask"),
        ],
        entry_node="start",
        terminal_conditions={"ask": None},
        config=GraphConfig(max_parallel_branches=1),
        checkpoint_store=store,
    )


async def test_restart_at_join_does_not_repeat_completed_branches(tmp_path):
    path = str(tmp_path / "waves.db")
    first = SQLiteProvider(path)
    await first.connect()
    nodes = {name: CountingNode(name) for name in ("start", "a", "b")}
    try:
        with pytest.raises(HumanInputRequiredError) as caught:
            await engine(DatabasePauseCheckpointStore(first), nodes).execute("go")
        checkpoint_id = caught.value.checkpoint_id
        assert [nodes[name].calls for name in nodes] == [1, 1, 1]
    finally:
        await first.disconnect()
    second = SQLiteProvider(path)
    await second.connect()
    nodes = {name: CountingNode(name) for name in ("start", "a", "b")}
    try:
        result = await engine(DatabasePauseCheckpointStore(second), nodes).resume(
            checkpoint_id, "yes"
        )
        assert result.is_ok()
        assert [nodes[name].calls for name in nodes] == [0, 0, 0]
        assert result.unwrap().final_state["a"] == 1
        assert result.unwrap().final_state["b"] == 1
    finally:
        await second.disconnect()
