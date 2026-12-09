"""Fresh executions cannot accept another run's graph-control state."""

# ruff: noqa: D103

import pytest

from quadkit.workflow.exceptions import HumanInputRequiredError
from quadkit.workflow.execution.runner import WorkflowRunner
from quadkit.workflow.graph.edge import WorkflowEdge
from quadkit.workflow.graph.engine import WorkflowEngine
from quadkit.workflow.graph.state import WorkflowState
from quadkit.workflow.nodes.human_node import HumanNode
from quadkit.workflow.nodes.subworkflow_node import SubworkflowNode

pytestmark = pytest.mark.asyncio


class Node:
    def __init__(self, name, calls):
        self.name, self.calls = name, calls

    async def execute(self, state):
        self.calls.append((self.name, state["_iteration"], list(state["_history"])))
        return {"output": self.name}


def graph(calls):
    return WorkflowEngine(
        "workflow",
        {"first": Node("first", calls), "second": Node("second", calls)},
        [WorkflowEdge(source="first", target="second")],
        "first",
        {"second": None},
    )


@pytest.mark.parametrize(
    "key",
    [
        "_resumed_from",
        "_iteration",
        "_history",
        "_paused_at",
        "_workflow_name",
        "_definition_version",
        "_checkpoint_id",
        "_custom",
        1,
        None,
    ],
)
async def test_fresh_execute_rejects_control_keys_before_any_effect(key):
    calls = []
    with pytest.raises(ValueError, match="public string keys"):
        await graph(calls).execute("request", state={key: "second"})
    assert calls == []


async def test_fresh_execute_with_public_state_starts_at_entry():
    calls = []
    result = await graph(calls).execute("request", state={"customer": "A"})
    assert [name for name, _, _ in calls] == ["first", "second"]
    assert result.unwrap().final_state["customer"] == "A"


async def test_runner_workflow_state_passes_only_public_values():
    calls = []
    original = WorkflowState(
        input="original", initial={"_resumed_from": "second", "customer": "A"}
    )
    result = await WorkflowRunner(graph(calls)).run("request", state=original)
    assert [name for name, _, _ in calls] == ["first", "second"]
    assert result.unwrap().final_state["customer"] == "A"
    assert original.get("_resumed_from") == "second"
    assert original.iteration == 0
    assert original.history == []


async def test_runner_mapping_with_control_keys_is_rejected():
    calls = []
    with pytest.raises(ValueError, match="public string keys"):
        await WorkflowRunner(graph(calls)).run(
            "request", state={"_resumed_from": "second"}
        )
    assert not calls


async def test_child_has_independent_history_and_never_reuses_parent_resume_position():
    calls = []
    child = graph(calls)
    parent = WorkflowEngine(
        "parent",
        {"start": Node("start", calls), "sub": SubworkflowNode("sub", workflow=child)},
        [WorkflowEdge(source="start", target="sub")],
        "start",
        {"sub": None},
    )
    # A direct snapshot is an explicit operator-supplied resume, not a fresh start.
    snapshot = {
        "input": "request",
        "_paused_at": "sub",
        "_history": [("start", {"output": "start"})],
        "_iteration": 1,
    }
    result = await parent.resume(snapshot, "yes")
    assert [name for name, _, _ in calls] == ["first", "second"]
    assert calls[0][1:] == (0, [])
    final = result.unwrap().final_state
    assert final["_iteration"] == 2
    assert [entry[0] for entry in final["_history"]] == ["start", "sub"]
    assert snapshot["_iteration"] == 1
    assert len(snapshot["_history"]) == 1


async def test_real_pause_still_resumes_from_paused_node():
    calls = []
    human = HumanNode("ask", output_key="answer")
    workflow = WorkflowEngine(
        "workflow",
        {"first": Node("first", calls), "ask": human},
        [WorkflowEdge(source="first", target="ask")],
        "first",
        {"ask": None},
    )
    with pytest.raises(HumanInputRequiredError) as paused:
        await workflow.execute("request")
    result = await workflow.resume(paused.value.checkpoint_id, "yes")
    assert result.unwrap().final_state["answer"] == "yes"
    assert [name for name, _, _ in calls] == ["first"]


async def test_child_custom_input_key_is_not_overwritten_by_parent_input():
    seen = []

    class Child:
        async def execute(self, state):
            seen.append(state["input"])
            return {"output": state["input"]}

    child = WorkflowEngine("child", {"only": Child()}, [], "only", {"only": None})
    node = SubworkflowNode("sub", workflow=child, input_key="payload")
    output = await node.execute({"input": "parent", "payload": "child"})
    assert output == {"output": "child"}
    assert seen == ["child"]
