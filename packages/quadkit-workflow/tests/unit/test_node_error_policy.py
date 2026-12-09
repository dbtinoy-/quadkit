"""Per-step error policy tests (on_error: fail | skip | retry)."""
from __future__ import annotations

from typing import Any

import pytest

from quadkit.result import Ok
from quadkit.workflow import WorkflowBuilder
from quadkit.workflow.config import GraphConfig
from quadkit.workflow.exceptions import NodeExecutionError
from quadkit.workflow.graph.node import AbstractWorkflowNode


class _CountingFailingNode(AbstractWorkflowNode):
    """Node that fails the first N times, then succeeds with {"ok": True}."""

    def __init__(self, name: str, *, fail_times: int = 1) -> None:
        super().__init__(name)
        self.fail_times = fail_times
        self.calls = 0

    async def execute(self, state: dict[str, Any]) -> dict[str, Any]:
        self.calls += 1
        if self.calls <= self.fail_times:
            raise RuntimeError(f"intentional failure {self.calls}")
        return {"ok": True, "call": self.calls}


class _AlwaysFailingNode(AbstractWorkflowNode):
    def __init__(self, name: str = "bad") -> None:
        super().__init__(name)

    async def execute(self, state: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("always fails")


class _SucceedingNode(AbstractWorkflowNode):
    def __init__(self, name: str = "ok") -> None:
        super().__init__(name)

    async def execute(self, state: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, "value": 42}


def _two_step_builder(*, first_policy: dict[str, Any]) -> WorkflowBuilder:
    """Linear graph: fail_node -> ok_node."""
    b = WorkflowBuilder("test", config=GraphConfig(node_timeout=0))
    b.add_node("fail_node", node=_AlwaysFailingNode("fail_node"), **first_policy)
    b.add_node("ok_node", node=_SucceedingNode("ok_node"), on_error="fail")
    b.add_edge("fail_node", "ok_node")
    b.set_entry("fail_node")
    b.set_terminal("ok_node")
    return b


@pytest.mark.asyncio
async def test_on_error_fail_raises_and_stops() -> None:
    """Default (on_error='fail'): NodeExecutionError is raised out of execute."""
    b = _two_step_builder(first_policy={"on_error": "fail"})
    engine = b.build()
    with pytest.raises(NodeExecutionError) as excinfo:
        await engine.execute("hi")
    assert excinfo.value.node == "fail_node"


@pytest.mark.asyncio
async def test_on_error_skip_continues() -> None:
    """on_error='skip': error is recorded in state, workflow continues to terminal."""
    b = _two_step_builder(first_policy={"on_error": "skip"})
    engine = b.build()
    res = await engine.execute("hi")
    assert isinstance(res, Ok), f"expected Ok, got {res}"
    state = res.unwrap().final_state
    # Error recorded in _node_errors.
    assert "fail_node" in state["_node_errors"]
    # The downstream node ran and produced its output.
    assert state.get("value") == 42


@pytest.mark.asyncio
async def test_on_error_retry_succeeds_within_retries() -> None:
    """on_error='retry' with max_retries >= failures eventually succeeds."""
    fail_then_ok = _CountingFailingNode("flaky", fail_times=2)
    b = WorkflowBuilder("test", config=GraphConfig(node_timeout=0))
    b.add_node("flaky", node=fail_then_ok, on_error="retry", max_retries=2)
    b.set_entry("flaky")
    b.set_terminal("flaky")
    engine = b.build()
    res = await engine.execute("hi")
    assert isinstance(res, Ok), f"expected Ok, got {res}"
    assert fail_then_ok.calls == 3  # 1 initial + 2 retries
    assert res.unwrap().final_state.get("ok") is True


@pytest.mark.asyncio
async def test_on_error_retry_exhausted_raises() -> None:
    """on_error='retry' with too few retries raises NodeExecutionError."""
    fail_then_ok = _CountingFailingNode("flaky", fail_times=5)
    b = WorkflowBuilder("test", config=GraphConfig(node_timeout=0))
    b.add_node("flaky", node=fail_then_ok, on_error="retry", max_retries=2)
    b.set_entry("flaky")
    b.set_terminal("flaky")
    engine = b.build()
    with pytest.raises(NodeExecutionError):
        await engine.execute("hi")
    assert fail_then_ok.calls == 3  # 1 initial + 2 retries, all failed


@pytest.mark.asyncio
async def test_on_error_retry_with_delay() -> None:
    """retry_delay_seconds is honored between attempts."""
    import time
    fail_then_ok = _CountingFailingNode("flaky", fail_times=1)
    b = WorkflowBuilder("test", config=GraphConfig(node_timeout=0))
    b.add_node(
        "flaky",
        node=fail_then_ok,
        on_error="retry",
        max_retries=1,
        retry_delay_seconds=0.05,
    )
    b.set_entry("flaky")
    b.set_terminal("flaky")
    engine = b.build()
    t0 = time.monotonic()
    res = await engine.execute("hi")
    elapsed = time.monotonic() - t0
    assert isinstance(res, Ok)
    assert fail_then_ok.calls == 2
    assert elapsed >= 0.04  # delay observed


@pytest.mark.asyncio
async def test_default_policy_is_fail() -> None:
    """add_node without policy kwargs raises NodeExecutionError (backward-compat)."""
    b = WorkflowBuilder("test", config=GraphConfig(node_timeout=0))
    b.add_node("bad", node=_AlwaysFailingNode("bad"))
    b.set_entry("bad")
    b.set_terminal("bad")
    engine = b.build()
    with pytest.raises(NodeExecutionError):
        await engine.execute("hi")


def test_invalid_on_error_rejected_at_build() -> None:
    """Unknown on_error mode raises ValueError from NodeExecutionPolicy validation."""
    b = WorkflowBuilder("test")
    with pytest.raises(ValueError, match="on_error"):
        b.add_node("n", node=_SucceedingNode("n"), on_error="explode")
