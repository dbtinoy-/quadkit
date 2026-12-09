"""Unit tests for the pause-state checkpoint contract and its memory store."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from quadkit.workflow.execution.checkpoint import WorkflowCheckpoint
from quadkit.workflow.execution.pause import (
    CheckpointStoreProtocol,
    resolve_store_result,
)
from quadkit.workflow.execution.pause_database import DatabasePauseCheckpointStore
from quadkit.workflow.graph.state import WorkflowState


class TestCheckpointStoreProtocolSurface:
    def test_in_memory_store_satisfies_protocol(self) -> None:
        assert isinstance(WorkflowCheckpoint(), CheckpointStoreProtocol)

    def test_database_store_satisfies_protocol(self) -> None:
        store = DatabasePauseCheckpointStore(MagicMock())
        assert isinstance(store, CheckpointStoreProtocol)

    @pytest.mark.asyncio
    async def test_resolve_store_result_passes_plain_values_through(self) -> None:
        assert await resolve_store_result("cp-1") == "cp-1"

    @pytest.mark.asyncio
    async def test_resolve_store_result_awaits_awaitables(self) -> None:
        async def _result() -> dict[str, object]:
            return {"a": 1}

        assert await resolve_store_result(_result()) == {"a": 1}


class TestWorkflowCheckpointSaveWithoutId:
    def test_save_state_generates_and_returns_identifier(self) -> None:
        cp = WorkflowCheckpoint()
        state = WorkflowState(input="refund")
        state.merge({"order": 42})

        checkpoint_id = cp.save(state)

        assert isinstance(checkpoint_id, str)
        assert checkpoint_id in cp
        loaded = cp.load(checkpoint_id)
        assert loaded is not None
        assert loaded["order"] == 42
        assert loaded["input"] == "refund"

    def test_generated_identifiers_are_unique(self) -> None:
        cp = WorkflowCheckpoint()
        first = cp.save(WorkflowState(input="a"))
        second = cp.save(WorkflowState(input="b"))
        assert first != second
        assert len(cp) == 2

    def test_save_accepts_a_plain_state_dict(self) -> None:
        cp = WorkflowCheckpoint()
        checkpoint_id = cp.save({"input": "go", "_paused_at": "ask"})
        loaded = cp.load(checkpoint_id)
        assert loaded is not None
        assert loaded["_paused_at"] == "ask"

    def test_generated_save_honours_capacity_limit(self) -> None:
        cp = WorkflowCheckpoint(max_size=1)
        first = cp.save(WorkflowState(input="a"))
        cp.save(WorkflowState(input="b"))
        assert cp.load(first) is None


class TestWorkflowCheckpointSaveWithId:
    def test_legacy_call_returns_the_given_identifier(self) -> None:
        cp = WorkflowCheckpoint()
        assert cp.save("cp1", WorkflowState(input="test")) == "cp1"

    def test_legacy_call_round_trips(self) -> None:
        cp = WorkflowCheckpoint()
        cp.save("cp1", WorkflowState(input="test"))
        loaded = cp.load("cp1")
        assert loaded is not None
        assert loaded["input"] == "test"

    def test_legacy_call_overwrites_in_place(self) -> None:
        cp = WorkflowCheckpoint()
        cp.save("cp1", WorkflowState(input="v1"))
        cp.save("cp1", WorkflowState(input="v2"))
        assert len(cp) == 1
        loaded = cp.load("cp1")
        assert loaded is not None
        assert loaded["input"] == "v2"

    def test_identifier_without_state_is_refused(self) -> None:
        cp = WorkflowCheckpoint()
        with pytest.raises(TypeError):
            cp.save("cp1")

    def test_non_string_identifier_is_refused(self) -> None:
        cp = WorkflowCheckpoint()
        with pytest.raises(TypeError):
            cp.save(123, WorkflowState(input="x"))  # type: ignore[call-overload]
