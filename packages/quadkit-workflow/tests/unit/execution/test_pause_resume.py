"""Unit tests for persist-before-pause and id-based resume."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from graph_helpers import ConstantNode
import pytest

from quadkit.workflow.exceptions import (
    HumanInputRequiredError,
    NodeExecutionError,
    WorkflowStateError,
    WorkflowVersionMismatchError,
)
from quadkit.workflow.execution.checkpoint import WorkflowCheckpoint
from quadkit.workflow.graph.builder import WorkflowBuilder
from quadkit.workflow.graph.edge import WorkflowEdge
from quadkit.workflow.graph.engine import WorkflowEngine
from quadkit.workflow.graph.node import AbstractWorkflowNode, NodeType
from quadkit.workflow.nodes.human_node import HumanNode


class _CountingNode(AbstractWorkflowNode):
    """Counts its own executions so tests can prove a step was not re-run."""

    def __init__(self, name: str) -> None:
        super().__init__(name, NodeType.CUSTOM)
        self.calls = 0

    async def execute(self, state: dict[str, Any]) -> dict[str, Any]:
        self.calls += 1
        return {"output": f"{self.name}:{self.calls}", "lookups": self.calls}


class _AsyncStore:
    """Minimal asynchronous store — exercises the awaitable store path."""

    def __init__(self) -> None:
        self._states: dict[str, dict[str, Any]] = {}

    async def save(self, state: Mapping[str, Any]) -> str:
        checkpoint_id = f"async-{len(self._states) + 1}"
        self._states[checkpoint_id] = dict(state)
        return checkpoint_id

    async def load(self, checkpoint_id: str) -> dict[str, Any] | None:
        return self._states.get(checkpoint_id)


class _ExplodingStore:
    """Store that always fails to persist."""

    def save(self, state: Mapping[str, Any]) -> str:
        raise RuntimeError("store unavailable")

    def load(self, checkpoint_id: str) -> dict[str, Any] | None:
        return None


def _refund_engine(
    *,
    store: Any | None = None,
    version: int = 1,
    lookup: AbstractWorkflowNode | None = None,
) -> WorkflowEngine:
    """lookup -> approval (human) -> credit, credit terminal."""
    return WorkflowEngine(
        name="refund",
        nodes={
            "lookup": lookup or _CountingNode("lookup"),
            "approval": HumanNode("approval", prompt="Approve {input}?"),
            "credit": ConstantNode("credit", credited=True, output="credited"),
        },
        edges=[
            WorkflowEdge(source="lookup", target="approval"),
            WorkflowEdge(source="approval", target="credit"),
        ],
        entry_node="lookup",
        terminal_conditions={"credit": None},
        version=version,
        checkpoint_store=store,
    )


class TestPersistBeforePause:
    @pytest.mark.asyncio
    async def test_pause_error_carries_checkpoint_id(self) -> None:
        engine = _refund_engine(store=WorkflowCheckpoint())
        with pytest.raises(HumanInputRequiredError) as exc_info:
            await engine.execute("refund order 42")
        assert exc_info.value.checkpoint_id
        assert exc_info.value.node == "approval"

    @pytest.mark.asyncio
    async def test_paused_state_is_in_the_store(self) -> None:
        store = WorkflowCheckpoint()
        engine = _refund_engine(store=store)
        with pytest.raises(HumanInputRequiredError) as exc_info:
            await engine.execute("refund order 42")

        checkpoint_id = exc_info.value.checkpoint_id
        assert checkpoint_id is not None
        saved = store.load(checkpoint_id)
        assert saved is not None
        assert saved["_paused_at"] == "approval"
        assert saved["_definition_version"] == 1
        assert saved["input"] == "refund order 42"

    @pytest.mark.asyncio
    async def test_default_engine_uses_an_in_memory_store(self) -> None:
        engine = _refund_engine()
        with pytest.raises(HumanInputRequiredError) as exc_info:
            await engine.execute("refund order 42")
        checkpoint_id = exc_info.value.checkpoint_id
        assert checkpoint_id is not None
        assert engine.checkpoint_store.load(checkpoint_id) is not None

    @pytest.mark.asyncio
    async def test_store_failure_fails_the_run_instead_of_pausing_silently(
        self,
    ) -> None:
        engine = _refund_engine(store=_ExplodingStore())
        with pytest.raises(NodeExecutionError) as exc_info:
            await engine.execute("refund order 42")
        assert "pause checkpoint" in str(exc_info.value)
        assert isinstance(exc_info.value.__cause__, RuntimeError)

    @pytest.mark.asyncio
    async def test_node_supplied_checkpoint_id_does_not_bypass_persistence(
        self,
    ) -> None:
        class _SelfCheckpointingNode(AbstractWorkflowNode):
            def __init__(self) -> None:
                super().__init__("ask", NodeType.HUMAN)

            async def execute(self, state: dict[str, Any]) -> dict[str, Any]:
                raise HumanInputRequiredError(
                    "Approve?", node="ask", checkpoint_id="node-owned"
                )

        store = _ExplodingStore()
        engine = WorkflowEngine(
            name="self-checkpointing",
            nodes={"ask": _SelfCheckpointingNode()},
            edges=[],
            entry_node="ask",
            terminal_conditions={"ask": None},
            checkpoint_store=store,
        )
        with pytest.raises(NodeExecutionError, match="pause checkpoint"):
            await engine.execute("go")

    @pytest.mark.asyncio
    async def test_pause_after_a_prior_step_is_persisted(self) -> None:
        store = WorkflowCheckpoint()
        engine = WorkflowEngine(
            name="fork",
            nodes={
                "start": ConstantNode("start", started=True, output="started"),
                "ask": HumanNode("ask", prompt="Approve?"),
                "finish": ConstantNode("finish", done=True, output="done"),
            },
            edges=[
                WorkflowEdge(source="start", target="ask"),
                WorkflowEdge(source="ask", target="finish"),
            ],
            entry_node="start",
            terminal_conditions={"finish": None},
            checkpoint_store=store,
        )
        with pytest.raises(HumanInputRequiredError) as exc_info:
            await engine.execute("go")
        checkpoint_id = exc_info.value.checkpoint_id
        assert checkpoint_id is not None
        saved = store.load(checkpoint_id)
        assert saved is not None
        assert saved["_paused_at"] == "ask"


class TestResumeById:
    @pytest.mark.asyncio
    async def test_resume_by_id_completes_the_run(self) -> None:
        lookup = _CountingNode("lookup")
        engine = _refund_engine(store=WorkflowCheckpoint(), lookup=lookup)
        with pytest.raises(HumanInputRequiredError) as exc_info:
            await engine.execute("refund order 42")

        result = await engine.resume(exc_info.value.checkpoint_id or "", "approved")

        assert result.is_ok()
        final_state = result.unwrap().final_state
        assert final_state["human_response"] == "approved"
        assert final_state["credited"] is True
        assert result.unwrap().terminated_at == "credit"

    @pytest.mark.asyncio
    async def test_resume_by_id_does_not_rerun_completed_steps(self) -> None:
        lookup = _CountingNode("lookup")
        engine = _refund_engine(store=WorkflowCheckpoint(), lookup=lookup)
        with pytest.raises(HumanInputRequiredError) as exc_info:
            await engine.execute("refund order 42")

        await engine.resume(exc_info.value.checkpoint_id or "", "approved")

        assert lookup.calls == 1

    @pytest.mark.asyncio
    async def test_resume_by_id_keeps_the_paused_node_resume_key(self) -> None:
        store = WorkflowCheckpoint()
        engine = WorkflowEngine(
            name="custom-key",
            nodes={"ask": HumanNode("ask", prompt="Confirm?", output_key="answer")},
            edges=[],
            entry_node="ask",
            terminal_conditions={"ask": None},
            checkpoint_store=store,
        )
        with pytest.raises(HumanInputRequiredError) as exc_info:
            await engine.execute("go")

        result = await engine.resume(exc_info.value.checkpoint_id or "", "yes")

        assert result.unwrap().final_state["answer"] == "yes"

    @pytest.mark.asyncio
    async def test_resume_with_unknown_id_is_refused(self) -> None:
        engine = _refund_engine(store=WorkflowCheckpoint())
        with pytest.raises(WorkflowStateError):
            await engine.resume("not-a-checkpoint", "approved")

    @pytest.mark.asyncio
    async def test_version_mismatch_is_refused_for_the_id_form(self) -> None:
        store = WorkflowCheckpoint()
        engine_v1 = _refund_engine(store=store, version=1)
        with pytest.raises(HumanInputRequiredError) as exc_info:
            await engine_v1.execute("refund order 42")

        engine_v2 = _refund_engine(store=store, version=2)
        with pytest.raises(WorkflowVersionMismatchError) as mismatch:
            await engine_v2.resume(exc_info.value.checkpoint_id or "", "approved")

        assert mismatch.value.expected_version == 1
        assert mismatch.value.actual_version == 2

    @pytest.mark.asyncio
    async def test_async_store_round_trip(self) -> None:
        store = _AsyncStore()
        engine = _refund_engine(store=store)
        with pytest.raises(HumanInputRequiredError) as exc_info:
            await engine.execute("refund order 42")

        result = await engine.resume(exc_info.value.checkpoint_id or "", "approved")

        assert result.is_ok()
        assert result.unwrap().final_state["human_response"] == "approved"


class TestResumeByState:
    @pytest.mark.asyncio
    async def test_state_form_still_resumes(self) -> None:
        engine = _refund_engine(store=WorkflowCheckpoint())
        checkpoint_state = {
            "input": "refund order 42",
            "_paused_at": "approval",
            "_definition_version": 1,
        }

        result = await engine.resume(checkpoint_state, "approved")

        assert result.unwrap().final_state["human_response"] == "approved"

    @pytest.mark.asyncio
    async def test_state_form_defaults_to_entry_when_pause_marker_is_absent(
        self,
    ) -> None:
        engine = _refund_engine(store=WorkflowCheckpoint())
        result = await engine.resume({"input": "go"}, "approved")
        assert result.is_ok()

    @pytest.mark.asyncio
    async def test_state_form_is_not_mutated(self) -> None:
        engine = _refund_engine(store=WorkflowCheckpoint())
        checkpoint_state = {"input": "go", "_paused_at": "approval"}
        await engine.resume(checkpoint_state, "approved")
        assert "human_response" not in checkpoint_state


class TestBuilderWiring:
    @pytest.mark.asyncio
    async def test_builder_set_checkpoint_store_is_used(self) -> None:
        store = WorkflowCheckpoint()
        engine = (
            WorkflowBuilder("refund")
            .add_node("lookup", node=_CountingNode("lookup"))
            .add_node("approval", node=HumanNode("approval", prompt="Approve?"))
            .add_node("credit", node=ConstantNode("credit", credited=True, output="x"))
            .add_edge("lookup", "approval")
            .add_edge("approval", "credit")
            .set_entry("lookup")
            .set_terminal("credit")
            .set_checkpoint_store(store)
            .build()
        )
        assert engine.checkpoint_store is store

        with pytest.raises(HumanInputRequiredError) as exc_info:
            await engine.execute("refund order 42")
        checkpoint_id = exc_info.value.checkpoint_id
        assert checkpoint_id is not None
        assert store.load(checkpoint_id) is not None

    def test_builder_default_leaves_the_engine_to_pick_a_store(self) -> None:
        engine = (
            WorkflowBuilder("noop")
            .add_node("only", node=ConstantNode("only", output="x"))
            .set_entry("only")
            .set_terminal("only")
            .build()
        )
        assert isinstance(engine.checkpoint_store, WorkflowCheckpoint)
