"""Pause checkpoint acknowledgements and recovery with real SQL providers."""

import asyncio
import os
from uuid import uuid4

import pytest

from quadkit.sql.providers.postgres_provider import PostgresProvider
from quadkit.sql.providers.sqlite_provider import SQLiteProvider
from quadkit.workflow.execution.pause_database import DatabasePauseCheckpointStore

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
async def test_real_ack_lost_reply_cancel_corruption_and_suppressed_write(
    backend, tmp_path
):
    if backend == "postgres" and not os.environ.get("QUADKIT_TEST_POSTGRES_URL"):
        pytest.skip("QUADKIT_TEST_POSTGRES_URL is required")
    provider = (
        PostgresProvider(os.environ["QUADKIT_TEST_POSTGRES_URL"])
        if backend == "postgres"
        else SQLiteProvider(str(tmp_path / "pauses.db"))
    )
    table = f"pause_boundary_{uuid4().hex}"
    await provider.connect()
    try:
        store = DatabasePauseCheckpointStore(provider, table)
        await store.save({"value": [1]}, checkpoint_id="cp")
        await store.save({"value": [2]}, checkpoint_id="cp")
        assert await DatabasePauseCheckpointStore(provider, table).load("cp") == {
            "value": [2]
        }
        assert await store.delete("not-found") is False
        execute = provider.execute

        async def lost(sql, params=None):
            result = await execute(sql, params)
            if sql.startswith("INSERT"):
                raise OSError("private details")
            return result

        provider.execute = lost
        with pytest.raises(RuntimeError, match="outcome unknown") as exc:
            await store.save({"value": [3]}, checkpoint_id="cp")
        assert "private" not in str(exc.value)
        provider.execute = execute
        assert await store.load("cp") == {"value": [3]}
        entered = asyncio.Event()

        async def paused(sql, params=None):
            result = await execute(sql, params)
            if sql.startswith("INSERT"):
                entered.set()
                await asyncio.Event().wait()
            return result

        provider.execute = paused
        task = asyncio.create_task(store.save({"value": [4]}, checkpoint_id="cp"))
        await asyncio.wait_for(entered.wait(), 10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        provider.execute = execute
        assert await store.load("cp") == {"value": [4]}
        placeholder = "?" if backend == "sqlite" else "$1"
        await provider.execute(
            f"UPDATE {table} SET state_json = {placeholder}",
            ['{"value": 1, "value": 2}'],
        )
        with pytest.raises(RuntimeError, match="Invalid pause checkpoint"):
            await store.load("cp")
        assert await store.delete("cp") is True
        if backend == "sqlite":
            await provider.execute(
                f"CREATE TRIGGER pause_suppress BEFORE INSERT ON {table} BEGIN SELECT RAISE(IGNORE); END"
            )
        else:
            await provider.execute(
                f"CREATE FUNCTION {table}_suppress() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NULL; END $$"
            )
            await provider.execute(
                f"CREATE TRIGGER pause_suppress BEFORE INSERT ON {table} FOR EACH ROW EXECUTE FUNCTION {table}_suppress()"
            )
        with pytest.raises(RuntimeError, match="outcome unknown"):
            await store.save({}, checkpoint_id="suppressed")
        assert await store.load("suppressed") is None
        if backend == "sqlite":
            await provider.execute("DROP TRIGGER pause_suppress")
        else:
            await provider.execute(f"DROP TRIGGER pause_suppress ON {table}")
        await store.save({"retained": True}, checkpoint_id="cp")
        if backend == "sqlite":
            await provider.execute(
                f"CREATE TRIGGER pause_no_delete BEFORE DELETE ON {table} BEGIN SELECT RAISE(IGNORE); END"
            )
        else:
            await provider.execute(
                f"CREATE TRIGGER pause_no_delete BEFORE DELETE ON {table} FOR EACH ROW EXECUTE FUNCTION {table}_suppress()"
            )
        # A zero-row delete acknowledgement cannot distinguish absence from suppression.
        assert await store.delete("cp") is False
        assert await store.load("cp") == {"retained": True}
    finally:
        await provider.execute(f"DROP TABLE IF EXISTS {table}")  # noqa: S608 -- generated identifier
        if backend == "postgres":
            await provider.execute(f"DROP FUNCTION IF EXISTS {table}_suppress()")
        await provider.disconnect()


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
async def test_resume_rejects_control_key_without_consuming_checkpoint(
    backend, tmp_path
):
    from quadkit.workflow.graph.engine import WorkflowEngine
    from quadkit.workflow.nodes.human_node import HumanNode

    if backend == "postgres" and not os.environ.get("QUADKIT_TEST_POSTGRES_URL"):
        pytest.skip("QUADKIT_TEST_POSTGRES_URL is required")
    provider = (
        PostgresProvider(os.environ["QUADKIT_TEST_POSTGRES_URL"])
        if backend == "postgres"
        else SQLiteProvider(str(tmp_path / "resume.db"))
    )
    table = f"pause_resume_{uuid4().hex}"
    await provider.connect()
    try:
        store = DatabasePauseCheckpointStore(provider, table)
        snapshot = {
            "input": "request",
            "_workflow_name": "approval",
            "_definition_version": 1,
            "_paused_at": "ask",
            "_history": [],
            "_iteration": 0,
        }
        await store.save(snapshot, checkpoint_id="id")
        node = HumanNode("ask", output_key="answer")
        engine = WorkflowEngine(
            "approval", {"ask": node}, [], "ask", {"ask": None}, checkpoint_store=store
        )
        with pytest.raises(ValueError, match="response key"):
            await engine.resume("id", "yes", response_key="_history")
        assert await store.load("id") == snapshot
        result = await engine.resume("id", "yes")
        assert result.unwrap().final_state["answer"] == "yes"
        # Existing resume is deliberately not single-use; no new lease is implied.
        assert await store.load("id") == snapshot
    finally:
        await provider.execute(f"DROP TABLE IF EXISTS {table}")  # noqa: S608 -- generated identifier
        await provider.disconnect()


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
async def test_resumed_parent_does_not_export_control_history_to_child(
    backend, tmp_path
):
    from quadkit.workflow.exceptions import HumanInputRequiredError
    from quadkit.workflow.graph.edge import WorkflowEdge
    from quadkit.workflow.graph.engine import WorkflowEngine
    from quadkit.workflow.nodes.human_node import HumanNode
    from quadkit.workflow.nodes.subworkflow_node import SubworkflowNode

    if backend == "postgres" and not os.environ.get("QUADKIT_TEST_POSTGRES_URL"):
        pytest.skip("QUADKIT_TEST_POSTGRES_URL is required")
    provider = (
        PostgresProvider(os.environ["QUADKIT_TEST_POSTGRES_URL"])
        if backend == "postgres"
        else SQLiteProvider(str(tmp_path / "nested.db"))
    )
    table = f"pause_nested_{uuid4().hex}"
    calls = []

    class Node:
        def __init__(self, name):
            self.name = name

        async def execute(self, state):
            calls.append((self.name, state["_iteration"], len(state["_history"])))
            return {"output": self.name}

    await provider.connect()
    try:
        store = DatabasePauseCheckpointStore(provider, table)
        child = WorkflowEngine(
            "child",
            {"child_start": Node("child_start"), "ask": Node("child_end")},
            [WorkflowEdge(source="child_start", target="ask")],
            "child_start",
            {"ask": None},
        )
        parent = WorkflowEngine(
            "parent",
            {
                "start": Node("parent_start"),
                "ask": HumanNode("ask"),
                "sub": SubworkflowNode("sub", workflow=child),
            },
            [
                WorkflowEdge(source="start", target="ask"),
                WorkflowEdge(source="ask", target="sub"),
            ],
            "start",
            {"sub": None},
            checkpoint_store=store,
        )
        with pytest.raises(HumanInputRequiredError) as paused:
            await parent.execute("request")
        checkpoint_id = paused.value.checkpoint_id
        saved = await store.load(checkpoint_id)
        # Reconstruct the engine and the store, as in a process restart.
        replacement = WorkflowEngine(
            "parent",
            parent._nodes,
            parent._edges,
            "start",
            {"sub": None},  # noqa: SLF001
            checkpoint_store=DatabasePauseCheckpointStore(provider, table),
        )
        result = await replacement.resume(checkpoint_id, "approved")
        assert calls == [
            ("parent_start", 0, 0),
            ("child_start", 0, 0),
            ("child_end", 1, 1),
        ]
        state = result.unwrap().final_state
        assert state["_iteration"] == 3
        assert [entry[0] for entry in state["_history"]] == ["start", "ask", "sub"]
        assert await store.load(checkpoint_id) == saved
    finally:
        await provider.execute(f"DROP TABLE IF EXISTS {table}")  # noqa: S608 -- generated identifier
        await provider.disconnect()


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
@pytest.mark.parametrize("operation", ["save", "load"])
async def test_swallowed_checkpoint_cancellation_does_not_continue(
    backend, operation, tmp_path
):
    from quadkit.workflow.config import GraphConfig
    from quadkit.workflow.graph.engine import WorkflowEngine
    from quadkit.workflow.nodes.human_node import HumanNode

    if backend == "postgres" and not os.environ.get("QUADKIT_TEST_POSTGRES_URL"):
        pytest.skip("QUADKIT_TEST_POSTGRES_URL is required")
    provider = (
        PostgresProvider(os.environ["QUADKIT_TEST_POSTGRES_URL"])
        if backend == "postgres"
        else SQLiteProvider(str(tmp_path / "cancel.db"))
    )
    table = f"pause_cancel_{uuid4().hex}"
    entered, calls = asyncio.Event(), []
    await provider.connect()
    try:
        store = DatabasePauseCheckpointStore(provider, table)

        class Proxy:
            async def save(self, state):
                result = await store.save(state, checkpoint_id="cp")
                if operation == "save":
                    entered.set()
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        return result
                return result

            async def load(self, checkpoint):
                result = await store.load(checkpoint)
                if operation == "load":
                    entered.set()
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        return result
                return result

        class After:
            async def execute(self, state):
                calls.append(state["human_response"])
                return {"output": "done"}

        from quadkit.workflow.graph.edge import WorkflowEdge

        engine = WorkflowEngine(
            "approval",
            {"ask": HumanNode("ask"), "after": After()},
            [WorkflowEdge(source="ask", target="after")],
            "ask",
            {"after": None},
            config=GraphConfig(node_timeout=0),
            checkpoint_store=Proxy(),
        )
        if operation == "load":
            await store.save(
                {
                    "input": "request",
                    "_paused_at": "ask",
                    "_workflow_name": "approval",
                    "_definition_version": 1,
                    "_iteration": 0,
                    "_history": [],
                },
                checkpoint_id="cp",
            )
        task = asyncio.create_task(
            engine.execute("request")
            if operation == "save"
            else engine.resume("cp", "yes")
        )
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert calls == []
        assert await store.load("cp") is not None
        # Reconcile the possibly committed checkpoint before deliberately resuming.
        fresh = WorkflowEngine(
            "approval",
            {"ask": HumanNode("ask"), "after": After()},
            [WorkflowEdge(source="ask", target="after")],
            "ask",
            {"after": None},
            config=GraphConfig(node_timeout=0),
            checkpoint_store=store,
        )
        assert (await fresh.resume("cp", "yes")).is_ok()
        assert calls == ["yes"]
    finally:
        await provider.execute(f"DROP TABLE IF EXISTS {table}")  # noqa: S608 -- generated identifier
        await provider.disconnect()
