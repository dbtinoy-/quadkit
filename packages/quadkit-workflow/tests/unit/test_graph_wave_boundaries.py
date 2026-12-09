"""Graph waves execute all routes and never expose an incomplete pause."""

import asyncio

import pytest

from quadkit.workflow.config import GraphConfig
from quadkit.workflow.exceptions import (
    CycleDetectedError,
    HumanInputRequiredError,
    NodeExecutionError,
)
from quadkit.workflow.execution.checkpoint import WorkflowCheckpoint
from quadkit.workflow.graph.edge import WorkflowEdge
from quadkit.workflow.graph.engine import WorkflowEngine
from quadkit.workflow.graph.node import AbstractWorkflowNode
from quadkit.workflow.graph.policy import NodeExecutionPolicy
from quadkit.workflow.nodes.human_node import HumanNode

pytestmark = pytest.mark.asyncio


class Node(AbstractWorkflowNode):
    def __init__(self, name, fn):
        super().__init__(name)
        self.fn = fn

    async def execute(self, state):
        return await self.fn(state)


def graph(nodes, edges, *, cfg=None, store=None, terminals=None, policies=None):
    return WorkflowEngine(
        name="wave",
        nodes=nodes,
        edges=[WorkflowEdge(source=a, target=b) for a, b in edges],
        entry_node="start",
        terminal_conditions=terminals or {},
        config=cfg or GraphConfig(node_timeout=0),
        checkpoint_store=store,
        node_policies=policies,
    )


async def test_all_parallel_successors_and_same_wave_join_execute():
    calls = []

    def node(name):
        async def run(state):
            calls.append(name)
            return {name: True}

        return Node(name, run)

    nodes = {name: node(name) for name in ("start", "a", "b", "x", "y", "join")}
    wf = graph(
        nodes,
        [
            ("start", "a"),
            ("start", "b"),
            ("a", "x"),
            ("b", "y"),
            ("x", "join"),
            ("y", "join"),
        ],
    )
    result = await wf.execute("go")
    assert calls == ["start", "a", "b", "x", "y", "join"]
    assert result.unwrap().iterations == 6
    assert all(result.unwrap().final_state[name] for name in nodes)


async def test_terminal_branch_does_not_discard_other_branch():
    calls = []

    def node(name):
        async def run(state):
            calls.append(name)
            return {}

        return Node(name, run)

    nodes = {name: node(name) for name in ("start", "a", "b", "tail", "ignored")}
    wf = graph(
        nodes,
        [("start", "a"), ("start", "b"), ("a", "ignored"), ("b", "tail")],
        terminals={"a": None},
    )
    await wf.execute("go")
    assert calls == ["start", "a", "b", "tail"]


@pytest.mark.parametrize(
    ("parallel", "limit", "expected"), [(True, 2, 2), (True, 1, 1), (False, 0, 1)]
)
async def test_limit_executes_every_branch_without_exceeding_concurrency(
    parallel, limit, expected
):
    active, high = 0, 0
    calls = []

    async def start(state):
        return {}

    def node(name):
        async def run(state):
            nonlocal active, high
            active += 1
            high = max(high, active)
            calls.append(name)
            await asyncio.sleep(0.01)
            active -= 1
            return {name: True}

        return Node(name, run)

    nodes = {"start": Node("start", start), **{str(i): node(str(i)) for i in range(5)}}
    cfg = GraphConfig(
        node_timeout=0,
        max_iterations=10,
        parallel_branches=parallel,
        max_parallel_branches=limit,
    )
    result = await graph(nodes, [("start", str(i)) for i in range(5)], cfg=cfg).execute(
        "go"
    )
    assert len(calls) == 5
    assert high == expected
    assert all(result.unwrap().final_state[str(i)] for i in range(5))


async def test_wave_budget_fails_before_any_branch_and_skip_cycles_terminate():
    calls = []

    async def run(state):
        calls.append(True)
        return {}

    nodes = {name: Node(name, run) for name in ("start", "a", "b")}
    wf = graph(
        nodes,
        [("start", "a"), ("start", "b")],
        cfg=GraphConfig(node_timeout=0, max_iterations=2),
    )
    with pytest.raises(CycleDetectedError):
        await wf.execute("go")
    assert len(calls) == 1

    async def fail(state):
        raise ValueError("private")

    wf = graph(
        {"start": Node("start", fail)},
        [("start", "start")],
        cfg=GraphConfig(node_timeout=0, max_iterations=2),
        policies={"start": NodeExecutionPolicy(on_error="skip")},
    )
    with pytest.raises(CycleDetectedError):
        await asyncio.wait_for(wf.execute("go"), 1)


@pytest.mark.parametrize("parallel", [True, False])
async def test_pause_in_wave_fails_without_creating_checkpoint(parallel):
    store = WorkflowCheckpoint()

    async def run(state):
        return {}

    wf = graph(
        {
            "start": Node("start", run),
            "ask": HumanNode("ask"),
            "other": Node("other", run),
        },
        [("start", "ask"), ("start", "other")],
        cfg=GraphConfig(node_timeout=0, parallel_branches=parallel),
        store=store,
    )
    with pytest.raises(NodeExecutionError, match="multi-node wave"):
        await wf.execute("go")
    assert len(store) == 0


async def test_single_node_pause_after_join_can_resume():
    async def run(state):
        return {}

    store = WorkflowCheckpoint()
    nodes = {name: Node(name, run) for name in ("start", "a", "b")}
    nodes["ask"] = HumanNode("ask")
    wf = graph(
        nodes, [("start", "a"), ("start", "b"), ("a", "ask"), ("b", "ask")], store=store
    )
    with pytest.raises(HumanInputRequiredError) as caught:
        await wf.execute("go")
    assert (await wf.resume(caught.value.checkpoint_id, "yes")).is_ok()


async def test_pause_in_wave_cancels_and_joins_sibling_before_error():
    entered = asyncio.Event()
    cleanup = asyncio.Event()
    release = asyncio.Event()

    async def start(state):
        return {}

    async def sibling(state):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleanup.set()
            await release.wait()
        return {}

    class Pauser(AbstractWorkflowNode):
        async def execute(self, state):
            await entered.wait()
            raise HumanInputRequiredError("private prompt")

    store = WorkflowCheckpoint()
    wf = graph(
        {
            "start": Node("start", start),
            "ask": Pauser("ask"),
            "sibling": Node("sibling", sibling),
        },
        [("start", "ask"), ("start", "sibling")],
        store=store,
    )
    task = asyncio.create_task(wf.execute("go"))
    await asyncio.wait_for(cleanup.wait(), 2)
    assert not task.done()
    release.set()
    with pytest.raises(NodeExecutionError, match="multi-node wave"):
        await task
    assert len(store) == 0


@pytest.mark.parametrize("node_timeout", [0, 5])
async def test_repeated_parent_cancellation_joins_children_once(node_timeout):
    entered = asyncio.Event()
    cleanup = asyncio.Event()
    release = asyncio.Event()
    cancellations = 0
    started = 0

    async def start(state):
        return {}

    async def child(state):
        nonlocal cancellations, started
        started += 1
        if started == 2:
            entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancellations += 1
            cleanup.set()
            await release.wait()
            raise

    wf = graph(
        {"start": Node("start", start), "a": Node("a", child), "b": Node("b", child)},
        [("start", "a"), ("start", "b")],
        cfg=GraphConfig(node_timeout=node_timeout),
    )
    task = asyncio.create_task(wf.execute("go"))
    await asyncio.wait_for(entered.wait(), 2)
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.wait_for(cleanup.wait(), 2)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cancellations == 2


@pytest.mark.parametrize("kind", ["unequal", "cycle"])
async def test_unaligned_branched_graph_fails_before_multi_node_wave(kind):
    from quadkit.workflow.exceptions import GraphValidationError

    calls = []

    async def run(state):
        calls.append(True)
        return {}

    nodes = {name: Node(name, run) for name in ("start", "a", "b", "tail")}
    edges = [("start", "a"), ("start", "b")]
    if kind == "unequal":
        edges += [("a", "tail"), ("b", "a")]
    else:
        edges += [("a", "start")]
    wf = graph(nodes, edges)
    with pytest.raises(GraphValidationError, match="unequal-depth"):
        await wf.execute("go")
    assert len(calls) == 1


async def test_unaligned_graph_can_take_a_single_conditional_route():
    calls = []

    def node(name):
        async def run(state):
            calls.append(name)
            return {}

        return Node(name, run)

    nodes = {name: node(name) for name in ("start", "a", "b")}
    wf = WorkflowEngine(
        name="conditional",
        nodes=nodes,
        entry_node="start",
        terminal_conditions={},
        edges=[
            WorkflowEdge("start", "a", condition=lambda _: True),
            WorkflowEdge("start", "b", condition=lambda _: False),
            WorkflowEdge("a", "b"),
        ],
    )
    await wf.execute("go")
    assert calls == ["start", "a", "b"]


async def test_serial_wave_stops_before_later_nodes_on_pause():
    calls = []

    async def start(state):
        return {}

    async def later(state):
        calls.append("later")
        return {}

    wf = graph(
        {
            "start": Node("start", start),
            "ask": HumanNode("ask"),
            "later": Node("later", later),
        },
        [("start", "ask"), ("start", "later")],
        cfg=GraphConfig(node_timeout=0, parallel_branches=False),
    )
    with pytest.raises(NodeExecutionError, match="multi-node wave"):
        await wf.execute("go")
    assert calls == []


async def test_task_creation_failure_closes_and_joins_owned_tasks(monkeypatch):
    original = asyncio.create_task
    created = []

    async def start(state):
        return {}

    async def work(state):
        await asyncio.Event().wait()

    wf = graph(
        {"start": Node("start", start), "a": Node("a", work), "b": Node("b", work)},
        [("start", "a"), ("start", "b")],
    )

    def create(coro, *args, **kwargs):
        if created:
            raise RuntimeError("private task factory error")
        task = original(coro, *args, **kwargs)
        created.append(task)
        return task

    monkeypatch.setattr(asyncio, "create_task", create)
    with pytest.raises(NodeExecutionError, match="Workflow execution failed") as exc:
        await wf.execute("go")
    assert "private" not in str(exc.value)
    assert len(created) == 1
    assert created[0].done()


async def test_total_timeout_waits_for_cancellation_cleanup():
    cleanup = asyncio.Event()
    release = asyncio.Event()

    async def start(state):
        return {}

    async def child(state):
        try:
            await asyncio.Event().wait()
        finally:
            cleanup.set()
            await release.wait()
        return {}

    wf = graph(
        {"start": Node("start", start), "a": Node("a", child), "b": Node("b", child)},
        [("start", "a"), ("start", "b")],
        cfg=GraphConfig(node_timeout=0, total_timeout=0.02),
    )
    task = asyncio.create_task(wf.execute("go"))
    await asyncio.wait_for(cleanup.wait(), 2)
    assert not task.done()
    release.set()
    assert (await asyncio.wait_for(task, 2)).is_err()
