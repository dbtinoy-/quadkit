"""Adversarial contract tests for strategy execution limits.

SECURITY.md ("Loop bounds") requires hosted CI plus an adversarial suite
before the loop bounds count as enforced rather than documented. This
module is that suite. It pins, per strategy:

- constructor validation: zero/negative/non-numeric limits fail fast with
  ``ValueError`` instead of silently misbehaving (a no-op agent, instant
  timeouts, unbounded truncation);
- exhaustion signaling: every loop strategy reports its spent budget via
  metadata (``max_iterations_reached`` / ``max_delegations_reached``) so a
  caller never mistakes an exhausted run for a successful one;
- hostile-LLM degradation: unknown tools, malformed arguments, timeouts,
  oversized observations, LLM failures, and governance breaches all
  degrade to records/``Err`` — except a governance breach, which must
  propagate (fail-closed), never degrade.

Already covered elsewhere and deliberately not duplicated here: ReAct
transient-error retries (``test_react_retry.py``), function-calling and
supervisor exhaustion flags (``test_function_calling.py``,
``test_supervisor_strategy.py``), plan step caps
(``test_plan_execute_failures.py``), and token accounting
(``test_token_accounting.py``).
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from quadkit.ai.agents.exceptions import BudgetExceededError
from quadkit.ai.agents.strategies.function_calling import FunctionCallingStrategy

pytestmark = pytest.mark.asyncio
from quadkit.ai.agents.strategies.plan_execute import PlanAndExecuteStrategy
from quadkit.ai.agents.strategies.react import ReActStrategy
from quadkit.ai.agents.strategies.reflexion import ReflexionStrategy
from quadkit.ai.agents.strategies.supervisor import SupervisorStrategy
from quadkit.ai.agents.tools.decorator import tool


class _Outcome:
    """Minimal Result shape: Ok(content) unless told otherwise."""

    def __init__(self, content: str) -> None:
        self._completion = SimpleNamespace(content=content, usage=None)

    def is_ok(self) -> bool:
        return True

    def is_err(self) -> bool:
        return False

    def unwrap(self) -> SimpleNamespace:
        return self._completion

    def unwrap_err(self) -> Any:
        raise AssertionError("unwrap_err on Ok")


class ScriptedLLM:
    """LLM fake playing a script: each entry is reply text or an exception to raise."""

    def __init__(self, script: list[str | BaseException]) -> None:
        self._script = list(script)
        self.call_count = 0

    async def complete(self, messages: object, **kwargs: object) -> _Outcome:
        if self.call_count >= len(self._script):
            raise AssertionError(
                f"LLM called {self.call_count + 1} times; script exhausted"
            )
        entry = self._script[self.call_count]
        self.call_count += 1
        if isinstance(entry, BaseException):
            raise entry
        return _Outcome(entry)


@tool
async def echo(text: str = "ok") -> str:
    """Echo a word back."""
    return f"echo:{text}"


@tool
async def hang() -> str:
    """Never returns on a useful timescale."""
    await asyncio.sleep(30)
    return "unreachable"


@tool
async def flood() -> str:
    """Return an oversized observation."""
    return "x" * 50_000


@tool
async def strict(*, order_id: str) -> str:
    """Look up an order; order_id is required."""
    return f"order:{order_id}"


def _action(name: str, args: str = "{}") -> str:
    return f"THOUGHT: acting\nACTION: {name}\nACTION_INPUT: {args}"


def _final(text: str) -> str:
    return f"THOUGHT: done\nFINAL_ANSWER: {text}"


class TestConstructorValidation:
    @pytest.mark.parametrize("value", [0, -1, -100, "10", None, True, 2.5])
    @pytest.mark.parametrize(
        "factory",
        [
            lambda v: ReActStrategy(max_iterations=v),
            lambda v: FunctionCallingStrategy(max_iterations=v),
            lambda v: ReflexionStrategy(max_iterations=v),
        ],
        ids=["react", "function_calling", "reflexion"],
    )
    def test_max_iterations_rejects_non_positive(
        self, factory: Any, value: Any
    ) -> None:
        with pytest.raises(ValueError, match="max_iterations"):
            factory(value)

    @pytest.mark.parametrize("value", [0, -1, "5", None, False])
    def test_max_delegations_rejects_non_positive(self, value: Any) -> None:
        with pytest.raises(ValueError, match="max_delegations"):
            SupervisorStrategy(sub_agents={}, executor=object(), max_delegations=value)  # type: ignore[arg-type]

    @pytest.mark.parametrize("value", [0, -3, "10", None, True])
    def test_max_steps_rejects_non_positive(self, value: Any) -> None:
        with pytest.raises(ValueError, match="max_steps"):
            PlanAndExecuteStrategy(max_steps=value)

    @pytest.mark.parametrize("value", [-1, -10, "2", None, True, 1.5])
    def test_max_replans_rejects_negative(self, value: Any) -> None:
        with pytest.raises(ValueError, match="max_replans"):
            PlanAndExecuteStrategy(max_replans=value)

    def test_max_replans_zero_means_never_replan(self) -> None:
        assert PlanAndExecuteStrategy(max_replans=0).max_replans == 0

    @pytest.mark.parametrize(
        "value", [0, -1, -0.5, float("inf"), float("nan"), "30", None, True]
    )
    @pytest.mark.parametrize(
        "factory",
        [
            lambda v: ReActStrategy(tool_timeout=v),
            lambda v: ReActStrategy(timeout=v),
            lambda v: FunctionCallingStrategy(tool_timeout=v),
            lambda v: FunctionCallingStrategy(timeout=v),
            lambda v: PlanAndExecuteStrategy(tool_timeout=v),
            lambda v: PlanAndExecuteStrategy(llm_timeout=v),
            lambda v: SupervisorStrategy(
                sub_agents={}, executor=object(), llm_timeout=v
            ),  # type: ignore[arg-type]
        ],
        ids=[
            "react-tool",
            "react-llm",
            "fc-tool",
            "fc-llm",
            "plan-tool",
            "plan-llm",
            "supervisor-llm",
        ],
    )
    def test_timeouts_reject_non_positive(self, factory: Any, value: Any) -> None:
        with pytest.raises(ValueError, match="timeout"):
            factory(value)

    @pytest.mark.parametrize("value", [0, -5, "3", None, False])
    @pytest.mark.parametrize(
        "factory",
        [
            lambda v: ReActStrategy(tool_max_retries=v),
            lambda v: FunctionCallingStrategy(tool_max_retries=v),
        ],
        ids=["react", "function_calling"],
    )
    def test_retries_reject_non_positive(self, factory: Any, value: Any) -> None:
        with pytest.raises(ValueError, match="tool_max_retries"):
            factory(value)

    @pytest.mark.parametrize("value", [0, -1, "100", None])
    @pytest.mark.parametrize(
        "factory",
        [
            lambda v: ReActStrategy(observation_max_chars=v),
            lambda v: FunctionCallingStrategy(observation_max_chars=v),
            lambda v: PlanAndExecuteStrategy(observation_max_chars=v),
        ],
        ids=["react", "function_calling", "plan_execute"],
    )
    def test_observation_cap_rejects_non_positive(
        self, factory: Any, value: Any
    ) -> None:
        with pytest.raises(ValueError, match="observation_max_chars"):
            factory(value)

    def test_smallest_valid_limits_accepted(self) -> None:
        react = ReActStrategy(
            max_iterations=1,
            tool_timeout=0.001,
            observation_max_chars=1,
            timeout=0.001,
            tool_max_retries=1,
        )
        assert (react.max_iterations, react.tool_max_retries) == (1, 1)
        assert react.tool_timeout == 0.001
        assert ReflexionStrategy(max_iterations=1).max_iterations == 1
        plan = PlanAndExecuteStrategy(max_steps=1, max_replans=0)
        assert (plan.max_steps, plan.max_replans) == (1, 0)


class TestReActExhaustion:
    async def test_exhaustion_flags_metadata_and_caps_tool_calls(self) -> None:
        llm = ScriptedLLM([_action("echo", '{"text": "again"}')] * 3)
        strategy = ReActStrategy(max_iterations=3)
        result = await strategy.execute(message="go", tools=[echo], history=[], llm=llm)  # type: ignore[arg-type]

        assert result.is_ok()
        assert llm.call_count == 3
        response = result.unwrap()
        assert response.message.startswith("[Max iterations reached]")
        assert response.metadata["strategy"] == "react"
        assert response.metadata["iterations"] == 3
        assert response.metadata["max_iterations_reached"] is True
        # One tool call per iteration: tool spend is bounded by the loop.
        assert len(response.tool_calls) == 3
        assert len(response.steps) == 3
        assert all(call.succeeded for call in response.tool_calls)

    async def test_single_iteration_budget(self) -> None:
        llm = ScriptedLLM([_action("echo")])
        strategy = ReActStrategy(max_iterations=1)
        result = await strategy.execute(message="go", tools=[echo], history=[], llm=llm)  # type: ignore[arg-type]

        assert result.is_ok()
        assert llm.call_count == 1
        response = result.unwrap()
        assert response.metadata["max_iterations_reached"] is True
        assert len(response.tool_calls) == 1


class TestReActHostileLLM:
    async def test_unknown_tool_is_recorded_and_loop_continues(self) -> None:
        llm = ScriptedLLM([_action("nope"), _final("recovered")])
        strategy = ReActStrategy(max_iterations=3)
        result = await strategy.execute(message="go", tools=[echo], history=[], llm=llm)  # type: ignore[arg-type]

        assert result.is_ok()
        response = result.unwrap()
        assert response.message == "recovered"
        assert "max_iterations_reached" not in response.metadata
        assert len(response.tool_calls) == 1
        assert response.tool_calls[0].error == "Unknown tool"
        assert not response.tool_calls[0].succeeded

    async def test_tool_timeout_is_recorded_and_loop_continues(self) -> None:
        llm = ScriptedLLM([_action("hang"), _final("moved on")])
        strategy = ReActStrategy(max_iterations=3, tool_timeout=0.01)
        result = await strategy.execute(message="go", tools=[hang], history=[], llm=llm)  # type: ignore[arg-type]

        assert result.is_ok()
        response = result.unwrap()
        assert response.message == "moved on"
        assert response.tool_calls[0].error == "Tool execution timed out after 0.01s"

    async def test_wrong_arguments_degrade_to_typed_record(self) -> None:
        llm = ScriptedLLM([_action("strict", '{"wrong": 1}'), _final("moved on")])
        strategy = ReActStrategy(max_iterations=3)
        result = await strategy.execute(
            message="go", tools=[strict], history=[], llm=llm
        )  # type: ignore[arg-type]

        assert result.is_ok()
        record = result.unwrap().tool_calls[0]
        assert record.error is not None
        assert "TypeError" in record.error
        assert not record.succeeded

    async def test_malformed_action_input_degrades_without_crash(self) -> None:
        llm = ScriptedLLM(
            [_action("strict", "just words, no braces at all"), _final("moved on")]
        )
        strategy = ReActStrategy(max_iterations=3)
        result = await strategy.execute(
            message="go", tools=[strict], history=[], llm=llm
        )  # type: ignore[arg-type]

        # Unparseable input becomes {} — the strict tool then fails on its
        # missing argument, but nothing raises out of the strategy.
        assert result.is_ok()
        record = result.unwrap().tool_calls[0]
        assert record.error is not None
        assert "TypeError" in record.error

    async def test_oversized_observation_is_truncated(self) -> None:
        llm = ScriptedLLM([_action("flood"), _final("summarised")])
        strategy = ReActStrategy(max_iterations=3, observation_max_chars=100)
        result = await strategy.execute(
            message="go", tools=[flood], history=[], llm=llm
        )  # type: ignore[arg-type]

        assert result.is_ok()
        response = result.unwrap()
        observation = response.steps[0].observation
        assert observation.endswith("[TRUNCATED]")
        assert len(observation) == 100 + len("\n[TRUNCATED]")

    async def test_llm_failure_returns_err_without_raise(self) -> None:
        llm = ScriptedLLM([RuntimeError("model down")])
        strategy = ReActStrategy(max_iterations=3)
        result = await strategy.execute(message="go", tools=[echo], history=[], llm=llm)  # type: ignore[arg-type]

        assert result.is_err()
        assert "empty response" in str(result.unwrap_err()).lower()

    async def test_governance_breach_propagates_fail_closed(self) -> None:
        llm = ScriptedLLM([BudgetExceededError("budget spent")])
        strategy = ReActStrategy(max_iterations=3)
        with pytest.raises(BudgetExceededError):
            await strategy.execute(message="go", tools=[echo], history=[], llm=llm)  # type: ignore[arg-type]

    async def test_guard_pipeline_is_consulted_with_tool_name(self) -> None:
        seen: list[dict[str, Any]] = []

        class _Pass:
            action = "pass"
            blocked = False
            final_content: str | None = None

        class _Pipeline:
            async def check_input(self, content: str, metadata: dict[str, Any]) -> Any:
                seen.append({"content": content, **metadata})
                return _GuardOk()

        class _GuardOk:
            def is_ok(self) -> bool:
                return True

            def is_err(self) -> bool:
                return False

            def unwrap(self) -> _Pass:
                return _Pass()

        llm = ScriptedLLM([_action("echo", '{"text": "hi"}'), _final("done")])
        strategy = ReActStrategy(max_iterations=3)
        result = await strategy.execute(
            message="go",
            tools=[echo],
            history=[],
            llm=llm,
            guard_pipeline=_Pipeline(),  # type: ignore[arg-type]
        )

        assert result.is_ok()
        assert len(seen) == 1
        assert seen[0]["tool_name"] == "echo"
        assert seen[0]["source"] == "tool_observation"
        assert "echo:hi" in seen[0]["content"]


class TestReflexionExhaustion:
    async def test_unconverged_run_sets_flag_and_keeps_refined_text(self) -> None:
        llm = ScriptedLLM(
            [
                "draft answer",
                "critique: needs work",
                "refined once",
                "critique: still needs work",
                "refined twice",
            ]
        )
        strategy = ReflexionStrategy(max_iterations=2)
        result = await strategy.execute(message="go", tools=[], history=[], llm=llm)  # type: ignore[arg-type]

        assert result.is_ok()
        assert llm.call_count == 5  # initial + 2 x (critique + refine)
        response = result.unwrap()
        assert response.message == "refined twice"
        assert not response.message.startswith("[Max iterations")
        assert response.metadata["strategy"] == "reflexion"
        assert response.metadata["iterations"] == 2
        assert response.metadata["max_iterations_reached"] is True

    async def test_converged_run_sets_no_flag(self) -> None:
        llm = ScriptedLLM(["draft", "NO_CHANGES_NEEDED: optimal"])
        strategy = ReflexionStrategy(max_iterations=5)
        result = await strategy.execute(message="go", tools=[], history=[], llm=llm)  # type: ignore[arg-type]

        assert result.is_ok()
        assert llm.call_count == 2  # initial + critique; no refinement pass
        response = result.unwrap()
        assert response.metadata["iterations"] == 1
        assert "max_iterations_reached" not in response.metadata

    async def test_mid_loop_llm_failure_degrades_without_false_flag(self) -> None:
        llm = ScriptedLLM(["draft", RuntimeError("model down")])
        strategy = ReflexionStrategy(max_iterations=5)
        result = await strategy.execute(message="go", tools=[], history=[], llm=llm)  # type: ignore[arg-type]

        # Degraded to the draft — and the run must not claim exhaustion for
        # a cycle budget it never consumed.
        assert result.is_ok()
        response = result.unwrap()
        assert response.message == "draft"
        assert response.metadata["iterations"] == 1
        assert "max_iterations_reached" not in response.metadata

    async def test_governance_breach_propagates_fail_closed(self) -> None:
        llm = ScriptedLLM(["draft", BudgetExceededError("budget spent")])
        strategy = ReflexionStrategy(max_iterations=5)
        with pytest.raises(BudgetExceededError):
            await strategy.execute(message="go", tools=[], history=[], llm=llm)  # type: ignore[arg-type]
