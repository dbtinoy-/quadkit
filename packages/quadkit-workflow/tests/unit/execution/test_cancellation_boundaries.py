"""Cancellation and timeout must not silently advance a workflow."""

# ruff: noqa: D103

import asyncio

import pytest

from quadkit.workflow.config import GraphConfig
from quadkit.workflow.exceptions import (
    GraphTimeoutError,
    HumanInputRequiredError,
    NodeExecutionError,
)
from quadkit.workflow.graph.edge import WorkflowEdge
from quadkit.workflow.graph.engine import WorkflowEngine
from quadkit.workflow.graph.policy import NodeExecutionPolicy
from quadkit.workflow.nodes.human_node import HumanNode

pytestmark = pytest.mark.asyncio


class Swallow:
    def __init__(self, entered, effects, outcome="return"):
        self.entered, self.effects, self.outcome = entered, effects, outcome

    async def execute(self, state):
        self.effects.append("first-started")
        self.entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.effects.append("first-cancelled")
            if self.outcome == "error":
                raise ValueError("sensitive") from None
            return {"output": "late"}


class Next:
    def __init__(self, effects):
        self.effects = effects

    async def execute(self, state):
        self.effects.append("next")
        return {"output": "next"}


def graph(first, effects, *, config, policies=None, store=None):
    return WorkflowEngine(
        "approval",
        {"first": first, "next": Next(effects)},
        [WorkflowEdge(source="first", target="next")],
        "first",
        {"next": None},
        config=config,
        node_policies=policies,
        checkpoint_store=store,
    )


@pytest.mark.parametrize("node_timeout", [0, 10])
@pytest.mark.parametrize("outcome", ["return", "error"])
async def test_swallowed_caller_cancel_does_not_start_successor(node_timeout, outcome):
    entered, effects = asyncio.Event(), []
    engine = graph(
        Swallow(entered, effects, outcome),
        effects,
        config=GraphConfig(node_timeout=node_timeout),
        policies={"first": NodeExecutionPolicy(on_error="skip")},
    )
    task = asyncio.create_task(engine.execute("request"))
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert effects == ["first-started", "first-cancelled"]


async def test_swallowed_timeout_does_not_report_node_success_or_continue():
    entered, effects = asyncio.Event(), []
    engine = graph(
        Swallow(entered, effects), effects, config=GraphConfig(node_timeout=0.02)
    )
    with pytest.raises(NodeExecutionError, match="timed out"):
        await asyncio.wait_for(engine.execute("request"), 2)
    assert effects == ["first-started", "first-cancelled"]


async def test_swallowed_total_timeout_does_not_start_successor():
    entered, effects = asyncio.Event(), []
    engine = graph(
        Swallow(entered, effects),
        effects,
        config=GraphConfig(node_timeout=0, total_timeout=0.02),
    )
    result = await asyncio.wait_for(engine.execute("request"), 2)
    assert result.is_err()
    assert isinstance(result.unwrap_err(), GraphTimeoutError)
    assert effects == ["first-started", "first-cancelled"]


@pytest.mark.parametrize("outcome", ["return", "error"])
async def test_swallowed_checkpoint_load_cancellation_does_not_resume(outcome):
    entered, effects = asyncio.Event(), []
    snapshot = {
        "input": "request",
        "_paused_at": "first",
        "_workflow_name": "approval",
        "_definition_version": 1,
        "_iteration": 0,
        "_history": [],
    }

    class Store:
        async def load(self, checkpoint):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                if outcome == "error":
                    raise ValueError("private") from None
                return snapshot

    engine = graph(
        Next(effects), effects, config=GraphConfig(node_timeout=0), store=Store()
    )
    task = asyncio.create_task(engine.resume("id", "yes"))
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert effects == []


@pytest.mark.parametrize("outcome", ["return", "error"])
async def test_swallowed_checkpoint_save_cancellation_does_not_report_pause(outcome):
    entered, saved = asyncio.Event(), []

    class Store:
        async def save(self, snapshot):
            saved.append(snapshot)
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                if outcome == "error":
                    raise ValueError("private") from None
                return "id"

    engine = WorkflowEngine(
        "approval",
        {"ask": HumanNode("ask")},
        [],
        "ask",
        {"ask": None},
        config=GraphConfig(node_timeout=0),
        checkpoint_store=Store(),
    )
    task = asyncio.create_task(engine.execute("request"))
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(saved) == 1  # save may already have committed


@pytest.mark.parametrize("mode", ["node", "total"])
async def test_delayed_event_loop_cannot_accept_late_result_or_start_successor(mode):
    import time

    effects = []

    class Blocking:
        async def execute(self, state):
            effects.append("first")
            time.sleep(0.04)  # noqa: ASYNC251 -- simulate an event-loop stall
            return {"output": "late"}

    config = GraphConfig(
        node_timeout=0.01 if mode == "node" else 0,
        total_timeout=0.01 if mode == "total" else 0,
    )
    engine = graph(Blocking(), effects, config=config)
    if mode == "node":
        with pytest.raises(NodeExecutionError, match="timed out"):
            await engine.execute("request")
    else:
        result = await engine.execute("request")
        assert result.is_err()
        assert isinstance(result.unwrap_err(), GraphTimeoutError)
    assert effects == ["first"]


async def test_total_timeout_blocks_retry_after_event_loop_was_stalled():
    import time

    calls = []

    class SlowFailure:
        async def execute(self, state):
            calls.append("attempt")
            time.sleep(0.04)  # noqa: ASYNC251 -- simulate an event-loop stall
            raise ValueError("failed after deadline")

    engine = graph(
        SlowFailure(),
        calls,
        config=GraphConfig(node_timeout=0, total_timeout=0.01),
        policies={"first": NodeExecutionPolicy(on_error="retry", max_retries=2)},
    )
    result = await engine.execute("request")
    assert result.is_err()
    assert isinstance(result.unwrap_err(), GraphTimeoutError)
    assert calls == ["attempt"]


@pytest.mark.parametrize("parallel", [False, True])
async def test_total_timeout_blocks_queued_branch_after_event_loop_stall(parallel):
    import time

    calls = []

    class Entry:
        async def execute(self, state):
            return {}

    class SlowBranch:
        async def execute(self, state):
            calls.append("slow")
            time.sleep(0.04)  # noqa: ASYNC251 -- simulate an event-loop stall
            return {}

    engine = WorkflowEngine(
        "wave",
        {"entry": Entry(), "slow": SlowBranch(), "next": Next(calls)},
        [
            WorkflowEdge(source="entry", target="slow"),
            WorkflowEdge(source="entry", target="next"),
        ],
        "entry",
        {"slow": None, "next": None},
        config=GraphConfig(
            node_timeout=0,
            total_timeout=0.01,
            parallel_branches=parallel,
            max_parallel_branches=1,
        ),
    )
    result = await engine.execute("request")
    assert result.is_err()
    assert isinstance(result.unwrap_err(), GraphTimeoutError)
    assert calls == ["slow"]


@pytest.mark.parametrize("outcome", ["error", "pause"])
async def test_late_exception_or_pause_is_classified_as_node_timeout(outcome):
    import time

    saved = []

    class Store:
        def save(self, value):
            saved.append(value)
            return "cp"

    class Slow:
        async def execute(self, state):
            time.sleep(0.04)  # noqa: ASYNC251 -- simulate an event-loop stall
            if outcome == "pause":
                raise HumanInputRequiredError("approval", node="first")
            raise ValueError("failed after deadline")

    engine = graph(Slow(), [], config=GraphConfig(node_timeout=0.01), store=Store())
    with pytest.raises(NodeExecutionError, match="timed out"):
        await engine.execute("request")
    assert saved == []


@pytest.mark.parametrize("outcome", ["return", "error"])
async def test_pause_save_after_total_deadline_is_unknown_not_success(outcome):
    import time

    saved = []

    class Store:
        async def save(self, state):
            saved.append(state)
            time.sleep(0.04)  # noqa: ASYNC251 -- simulate an event-loop stall
            if outcome == "error":
                raise ValueError("private")
            return "id"

    engine = WorkflowEngine(
        "approval",
        {"ask": HumanNode("ask")},
        [],
        "ask",
        {"ask": None},
        config=GraphConfig(node_timeout=0, total_timeout=0.01),
        checkpoint_store=Store(),
    )
    result = await engine.execute("request")
    assert result.is_err()
    assert isinstance(result.unwrap_err(), GraphTimeoutError)
    assert len(saved) == 1


@pytest.mark.parametrize("policy", ["retry", "skip"])
async def test_node_timeout_still_obeys_failure_policy(policy):
    entered, effects = asyncio.Event(), []
    engine = graph(
        Swallow(entered, effects),
        effects,
        config=GraphConfig(node_timeout=0.01),
        policies={"first": NodeExecutionPolicy(on_error=policy, max_retries=1)},
    )
    if policy == "retry":
        with pytest.raises(NodeExecutionError, match="timed out"):
            await engine.execute("request")
        assert effects == ["first-started", "first-cancelled"] * 2
    else:
        assert (await engine.execute("request")).is_ok()
        assert effects == ["first-started", "first-cancelled", "next"]


@pytest.mark.parametrize("mode", ["caller", "total"])
async def test_parallel_swallowed_cancellation_joins_children_without_successors(mode):
    entered = [asyncio.Event(), asyncio.Event()]
    effects = []

    class Entry:
        async def execute(self, state):
            return {}

    class Branch:
        def __init__(self, index):
            self.index = index

        async def execute(self, state):
            effects.append((self.index, "start"))
            entered[self.index].set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await asyncio.sleep(0)
                effects.append((self.index, "cleaned"))
                return {"output": "late"}

    engine = WorkflowEngine(
        "wave",
        {"entry": Entry(), "a": Branch(0), "b": Branch(1), "next": Next(effects)},
        [
            WorkflowEdge(source="entry", target="a"),
            WorkflowEdge(source="entry", target="b"),
            WorkflowEdge(source="a", target="next"),
            WorkflowEdge(source="b", target="next"),
        ],
        "entry",
        {"next": None},
        config=GraphConfig(
            node_timeout=0,
            total_timeout=0.1 if mode == "total" else 0,
            parallel_branches=True,
        ),
    )
    task = asyncio.create_task(engine.execute("request"))
    await asyncio.wait_for(asyncio.gather(*(e.wait() for e in entered)), 2)
    if mode == "caller":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        result = await asyncio.wait_for(task, 2)
        assert result.is_err()
        assert isinstance(result.unwrap_err(), GraphTimeoutError)
    assert sorted(effects) == [
        (0, "cleaned"),
        (0, "start"),
        (1, "cleaned"),
        (1, "start"),
    ]


async def test_engine_rejects_preexisting_pending_cancellation():
    effects = []
    engine = graph(Next(effects), effects, config=GraphConfig(node_timeout=0))

    async def caller():
        current = asyncio.current_task()
        assert current is not None
        current.cancel()
        try:
            await asyncio.sleep(0)
        except asyncio.CancelledError:
            pass
        await engine.execute("request")

    with pytest.raises(asyncio.CancelledError):
        await asyncio.create_task(caller())
    assert effects == []
