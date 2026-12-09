"""Fail-closed pause storage, identity and snapshot boundaries."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.contracts.data.sql.database import DeleteResult, QueryResult
from quadkit.workflow.exceptions import (
    HumanInputRequiredError,
    NodeExecutionError,
    WorkflowStateError,
)
from quadkit.workflow.execution.checkpoint import WorkflowCheckpoint
from quadkit.workflow.execution.pause_database import DatabasePauseCheckpointStore
from quadkit.workflow.graph.engine import WorkflowEngine
from quadkit.workflow.nodes.human_node import HumanNode

pytestmark = pytest.mark.asyncio


def result(rows=None, count=None, success=True):
    rows = [] if rows is None else rows
    return QueryResult(
        rows=rows,
        row_count=len(rows) if count is None else count,
        execution_time=0,
        success=success,
        error_message="private",
    )


def provider():
    p = MagicMock()
    p.name = "sqlite"
    p.execute = AsyncMock(side_effect=[result(), result(count=1)])
    p.execute_query = AsyncMock(return_value=result())
    p.execute_delete = AsyncMock(return_value=DeleteResult(1, 0, True))
    return p


def engine(store, name="approval"):
    return WorkflowEngine(
        name=name,
        nodes={"ask": HumanNode("ask", prompt="approve?")},
        edges=[],
        entry_node="ask",
        terminal_conditions={"ask": None},
        checkpoint_store=store,
    )


async def test_schema_failure_does_not_cache_and_write_ack_is_required():
    p = provider()
    p.execute = AsyncMock(
        side_effect=[result(success=False), result(), result(count=1)]
    )
    store = DatabasePauseCheckpointStore(p)
    with pytest.raises(RuntimeError, match="initialize") as exc:
        await store.save({})
    assert "private" not in str(exc.value)
    assert not store._schema_ready
    await store.save({})
    assert p.execute.await_count == 3


@pytest.mark.parametrize(
    "ack",
    [None, result(success=False), result(count=0), result(count=2), result(count=True)],
)
async def test_save_rejects_invalid_acknowledgements(ack):
    p = provider()
    p.execute = AsyncMock(side_effect=[result(), ack])
    with pytest.raises(RuntimeError, match="outcome unknown") as exc:
        await DatabasePauseCheckpointStore(p).save({"secret": "private"})
    assert "private" not in str(exc.value)


@pytest.mark.parametrize(
    "bad",
    [
        None,
        result(success=False),
        result(count=2),
        result(count=True),
        result([{"checkpoint_id": "other", "state_json": "{}"}]),
        result([{"checkpoint_id": "cp", "state_json": "[]"}]),
        result([{"checkpoint_id": "cp", "state_json": '{"x":1,"x":2}'}]),
        result([{"checkpoint_id": "cp", "state_json": '{"x":NaN}'}]),
    ],
)
async def test_load_rejects_malformed_results_and_payloads(bad):
    p = provider()
    p.execute_query = AsyncMock(return_value=bad)
    with pytest.raises(RuntimeError):
        await DatabasePauseCheckpointStore(p).load("cp")


@pytest.mark.parametrize(
    "ack",
    [
        None,
        DeleteResult(1, 0, False),
        DeleteResult(True, 0, True),
        DeleteResult(2, 0, True),
    ],
)
async def test_delete_requires_strict_ack(ack):
    p = provider()
    p.execute_delete = AsyncMock(return_value=ack)
    with pytest.raises(RuntimeError, match="outcome unknown"):
        await DatabasePauseCheckpointStore(p).delete("cp")


async def test_snapshots_are_detached_on_save_and_load():
    store = WorkflowCheckpoint()
    source = {"_history": [("x", {"data": [1]})], "nested": {"items": [2]}}
    key = store.save(source)
    source["nested"]["items"].append(3)
    first = store.load(key)
    first["_history"][0][1]["data"].append(4)
    first["nested"]["items"].append(5)
    assert store.load(key) == {
        "_history": [("x", {"data": [1]})],
        "nested": {"items": [2]},
    }
    with pytest.raises(ValueError, match="max_size"):
        WorkflowCheckpoint(max_size=True)


async def test_sql_state_snapshot_precedes_schema_await():
    p = provider()
    entered, release = asyncio.Event(), asyncio.Event()

    async def execute(sql, *args):
        if sql.startswith("CREATE"):
            entered.set()
            await release.wait()
            return result()
        return result(count=1)

    p.execute = AsyncMock(side_effect=execute)
    store = DatabasePauseCheckpointStore(p)
    state = {"_definition_version": 1, "nested": [1], "_history": [("a", {"x": [1]})]}
    task = asyncio.create_task(store.save(state))
    await asyncio.wait_for(entered.wait(), 3)
    state["nested"].append(2)
    state["_definition_version"] = 2
    release.set()
    await task
    params = p.execute.await_args_list[-1].args[1]
    assert params[1] == 1
    assert '"nested":[1]' in params[2]
    assert '"_history":[["a",{"x":[1]}]]' in params[2]


@pytest.mark.parametrize("bad", [float("nan"), (1, 2), {1: "x"}, b"abc"])
async def test_sql_refuses_coercible_or_nonfinite_values_before_write(bad):
    p = provider()
    with pytest.raises(ValueError, match="strict JSON"):
        await DatabasePauseCheckpointStore(p).save({"private": bad})
    p.execute.assert_not_awaited()


async def test_bad_save_ack_and_node_supplied_id_cannot_produce_pause():
    class Bad:
        def save(self, state):
            return None

        def load(self, key):
            return None

    with pytest.raises(NodeExecutionError, match="pause checkpoint"):
        await engine(Bad()).execute("hello")


async def test_resume_rejects_wrong_workflow_version_or_pause_node_before_effects():
    store = WorkflowCheckpoint()
    original = engine(store)
    with pytest.raises(HumanInputRequiredError) as caught:
        await original.execute("hello")
    key = caught.value.checkpoint_id
    with pytest.raises(WorkflowStateError, match="identity"):
        await engine(store, "different").resume(key, "yes")
    for change in (
        {"_paused_at": "missing"},
        {"_paused_at": None},
        {"_definition_version": True},
        {"_workflow_name": None},
        {"_iteration": -1},
        {"_iteration": True},
        {"_history": [["ask", {}]]},
        {"_history": "invalid"},
    ):
        snapshot = store.load(key)
        snapshot.update(change)
        store.save("bad", snapshot)
        with pytest.raises(WorkflowStateError):
            await original.resume("bad", "yes")
    snapshot = store.load(key)
    del snapshot["_definition_version"]
    store.save("legacy", snapshot)
    with pytest.raises(WorkflowStateError, match="version"):
        await original.resume("legacy", "yes")


async def test_resuming_same_checkpoint_twice_repeats_effects():
    from quadkit.workflow.graph.edge import WorkflowEdge
    from quadkit.workflow.graph.node import AbstractWorkflowNode, NodeType

    class Effect(AbstractWorkflowNode):
        def __init__(self):
            super().__init__("effect", NodeType.CUSTOM)
            self.calls = 0

        async def execute(self, state):
            self.calls += 1
            return {"done": True}

    effect = Effect()
    store = WorkflowCheckpoint()
    workflow = WorkflowEngine(
        name="repeat",
        nodes={"ask": HumanNode("ask", prompt="approve?"), "effect": effect},
        edges=[WorkflowEdge(source="ask", target="effect")],
        entry_node="ask",
        terminal_conditions={"effect": None},
        checkpoint_store=store,
    )
    with pytest.raises(HumanInputRequiredError) as caught:
        await workflow.execute("start")
    await workflow.resume(caught.value.checkpoint_id, "yes")
    await workflow.resume(caught.value.checkpoint_id, "yes")
    assert effect.calls == 2


async def test_resume_does_not_mutate_nested_caller_or_stored_history():
    store = WorkflowCheckpoint()
    workflow = engine(store)
    with pytest.raises(HumanInputRequiredError) as caught:
        await workflow.execute("start")
    before = store.load(caught.value.checkpoint_id)
    await workflow.resume(caught.value.checkpoint_id, "yes")
    assert store.load(caught.value.checkpoint_id) == before
    direct = {"_paused_at": "ask", "_history": [], "nested": [1]}
    await workflow.resume(direct, "yes")
    assert direct == {"_paused_at": "ask", "_history": [], "nested": [1]}
