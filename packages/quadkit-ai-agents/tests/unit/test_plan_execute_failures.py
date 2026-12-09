"""Offline failure-path tests for the Plan-and-Execute strategy."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from typing import Any

import pytest

from quadkit.ai.agents.exceptions import BudgetExceededError
from quadkit.ai.agents.strategies.plan_execute import PlanAndExecuteStrategy
from quadkit.ai.agents.strategies.plan_execute_executor import call_llm

pytestmark = pytest.mark.asyncio


class _Completion:
    def __init__(self, content: str) -> None:
        self.content = content


class _Result:
    def __init__(self, content: str) -> None:
        self._completion = _Completion(content)

    def is_ok(self) -> bool:
        return True

    def unwrap(self) -> _Completion:
        return self._completion


class _SequenceLLM:
    """Return local canned responses and retain prompts for assertions."""

    def __init__(self, responses: Iterable[str]) -> None:
        self._responses = iter(responses)
        self.messages: list[list[Any]] = []

    async def complete(self, messages: list[Any]) -> _Result:
        self.messages.append(messages)
        try:
            response = next(self._responses)
        except StopIteration as exc:
            raise AssertionError("Unexpected LLM call in test") from exc
        return _Result(response)


class _FailingLookupTool:
    name = "lookup"
    description = "Look up a value in a local test fixture."

    async def execute(self, query: str) -> str:
        del query
        raise RuntimeError("PRIVATE-CANARY /srv/tenant-42/secrets.txt")


class _BlockingLLM:
    def __init__(self) -> None:
        self.cancelled = asyncio.Event()

    async def complete(self, messages: list[Any]) -> _Result:
        del messages
        try:
            await asyncio.Event().wait()
        finally:
            self.cancelled.set()
        raise AssertionError("The blocked call should be cancelled by its timeout")


class _BlockingTool:
    name = "wait"
    description = "Wait for a local test event."

    def __init__(self, cancelled: asyncio.Event) -> None:
        self.cancelled = cancelled

    async def execute(self) -> None:
        try:
            await asyncio.Event().wait()
        finally:
            self.cancelled.set()


class _ReasoningTimeoutLLM:
    """Timeout one reasoning call between planned and fallback responses."""

    def __init__(self) -> None:
        self.cancelled = asyncio.Event()
        self.messages: list[list[Any]] = []
        self._responses = iter(
            [
                (
                    "PLAN:\n"
                    "1. [REASON] Compute the requested result\n"
                    "2. [REASON] Obsolete original follow-up"
                ),
                "PLAN:\n1. [REASON] Use the safe fallback result",
                "STEP_RESULT: The fallback result is available.",
                "FINAL_ANSWER: Recovered after reasoning timeout.",
            ]
        )
        self._calls = 0

    async def complete(self, messages: list[Any]) -> _Result:
        self.messages.append(messages)
        self._calls += 1
        if self._calls == 2:
            try:
                await asyncio.Event().wait()
            finally:
                self.cancelled.set()
        try:
            return _Result(next(self._responses))
        except StopIteration as exc:
            raise AssertionError("Unexpected LLM call in test") from exc


def _prompt(messages: list[Any]) -> str:
    return "\n".join(message.content for message in messages)


async def test_llm_timeout_cancels_pending_call() -> None:
    llm = _BlockingLLM()

    response = await call_llm(llm, [], timeout=0.01)

    assert response is None
    assert llm.cancelled.is_set()


async def test_llm_blank_response_is_treated_as_empty() -> None:
    llm = _SequenceLLM([" \n\t"])

    response = await call_llm(llm, [], timeout=1.0)

    assert response is None


async def test_llm_budget_breach_propagates_without_degrading_to_timeout() -> None:
    budget_error = BudgetExceededError("governance budget denied")

    class _BudgetDeniedLLM:
        async def complete(self, messages: list[Any]) -> _Result:
            del messages
            raise budget_error

    with pytest.raises(BudgetExceededError) as exc_info:
        await call_llm(_BudgetDeniedLLM(), [], timeout=1.0)

    assert exc_info.value is budget_error


async def test_tool_timeout_triggers_replan_and_cancels_tool() -> None:
    cancelled = asyncio.Event()
    llm = _SequenceLLM(
        [
            (
                "PLAN:\n"
                "1. [TOOL:wait] Wait for the local signal\n"
                "2. [REASON] Obsolete original follow-up"
            ),
            "ACTION: wait\nACTION_INPUT: {}",
            "PLAN:\n1. [REASON] Use the safe fallback value",
            "STEP_RESULT: The fallback value is available.",
            "FINAL_ANSWER: Recovered after timeout.",
        ]
    )
    strategy = PlanAndExecuteStrategy(
        max_steps=5,
        max_replans=1,
        tool_timeout=0.01,
        llm_timeout=1.0,
    )

    result = await strategy.execute(
        message="Wait for the signal",
        tools=[_BlockingTool(cancelled)],
        history=[],
        llm=llm,
    )

    assert result.is_ok()
    response = result.unwrap()
    assert response.message == "Recovered after timeout."
    assert response.metadata["replans"] == 1
    assert len(response.tool_calls) == 1
    assert response.tool_calls[0].error == "Tool execution timed out after 0.01s"
    assert cancelled.is_set()


async def test_replan_limit_stops_after_a_second_tool_failure() -> None:
    llm = _SequenceLLM(
        [
            (
                "PLAN:\n"
                "1. [TOOL:lookup] Make the first lookup\n"
                "2. [REASON] Obsolete original follow-up"
            ),
            'ACTION: lookup\nACTION_INPUT: {"query": "first"}',
            (
                "PLAN:\n"
                "1. [TOOL:lookup] Retry using the fallback route\n"
                "2. [REASON] Pending replacement step must not run"
            ),
            'ACTION: lookup\nACTION_INPUT: {"query": "retry"}',
            "FINAL_ANSWER: Stopped after the configured replan limit.",
        ]
    )
    strategy = PlanAndExecuteStrategy(max_steps=5, max_replans=1)

    result = await strategy.execute(
        message="Look up the sample twice if needed",
        tools=[_FailingLookupTool()],
        history=[],
        llm=llm,
    )

    assert result.is_ok()
    response = result.unwrap()
    assert response.metadata["replans"] == 1
    assert response.metadata["plan_steps"] == 2
    assert len(response.tool_calls) == 2
    assert all(
        record.error == "Tool execution failed (RuntimeError)"
        for record in response.tool_calls
    )
    assert len(llm.messages) == 5

    synthesis_prompt = _prompt(llm.messages[-1])
    assert "Step 1 (failed)" in synthesis_prompt
    assert "Step 2 (failed)" in synthesis_prompt
    assert "Obsolete original follow-up" not in synthesis_prompt
    assert "Pending replacement step must not run" not in synthesis_prompt


async def test_failed_tool_replans_and_skips_obsolete_steps() -> None:
    llm = _SequenceLLM(
        [
            (
                "PLAN:\n"
                "1. [TOOL:lookup] Look up the requested value\n"
                "2. [REASON] Obsolete original follow-up"
            ),
            'ACTION: lookup\nACTION_INPUT: {"query": "sample"}',
            "PLAN:\n1. [REASON] Use the safe fallback value",
            "STEP_RESULT: The fallback value is available.",
            "FINAL_ANSWER: Recovered with the fallback.",
        ]
    )
    strategy = PlanAndExecuteStrategy(max_steps=5, max_replans=1)

    result = await strategy.execute(
        message="Find the sample value",
        tools=[_FailingLookupTool()],
        history=[],
        llm=llm,
    )

    assert result.is_ok()
    response = result.unwrap()
    assert response.message == "Recovered with the fallback."
    assert response.metadata["replans"] == 1
    assert len(response.tool_calls) == 1
    assert response.tool_calls[0].error == "Tool execution failed (RuntimeError)"
    assert len(llm.messages) == 5

    prompts = "\n".join(_prompt(messages) for messages in llm.messages)
    assert "PRIVATE-CANARY" not in prompts
    synthesis_prompt = _prompt(llm.messages[-1])
    assert "Obsolete original follow-up" not in synthesis_prompt
    assert "Use the safe fallback value" in synthesis_prompt


async def test_failed_tool_skips_pending_steps_when_replanning_disabled() -> None:
    llm = _SequenceLLM(
        [
            (
                "PLAN:\n"
                "1. [TOOL:lookup] Look up the requested value\n"
                "2. [REASON] Obsolete original follow-up"
            ),
            'ACTION: lookup\nACTION_INPUT: {"query": "sample"}',
            "FINAL_ANSWER: Stopped without another attempt.",
        ]
    )
    strategy = PlanAndExecuteStrategy(max_steps=5, max_replans=0)

    result = await strategy.execute(
        message="Find the sample value",
        tools=[_FailingLookupTool()],
        history=[],
        llm=llm,
    )

    assert result.is_ok()
    response = result.unwrap()
    assert response.metadata["replans"] == 0
    assert response.metadata["plan_steps"] == 1
    assert len(response.tool_calls) == 1
    assert len(llm.messages) == 3

    synthesis_prompt = _prompt(llm.messages[-1])
    assert "Step 1 (failed)" in synthesis_prompt
    assert "Obsolete original follow-up" not in synthesis_prompt


async def test_empty_replan_skips_pending_original_steps() -> None:
    llm = _SequenceLLM(
        [
            (
                "PLAN:\n"
                "1. [TOOL:lookup] Look up the requested value\n"
                "2. [REASON] Obsolete original follow-up"
            ),
            'ACTION: lookup\nACTION_INPUT: {"query": "sample"}',
            "I could not create a replacement plan.",
            "FINAL_ANSWER: Stopped after replanning failed.",
        ]
    )
    strategy = PlanAndExecuteStrategy(max_steps=5, max_replans=1)

    result = await strategy.execute(
        message="Find the sample value",
        tools=[_FailingLookupTool()],
        history=[],
        llm=llm,
    )

    assert result.is_ok()
    response = result.unwrap()
    assert response.metadata["replans"] == 1
    assert response.metadata["plan_steps"] == 1
    assert len(llm.messages) == 4

    replan_prompt = _prompt(llm.messages[2])
    assert "Obsolete original follow-up" in replan_prompt
    synthesis_prompt = _prompt(llm.messages[-1])
    assert "Step 1 (failed)" in synthesis_prompt
    assert "Obsolete original follow-up" not in synthesis_prompt


async def test_max_steps_caps_model_generated_initial_plan() -> None:
    llm = _SequenceLLM(
        [
            (
                "PLAN:\n"
                "1. [REASON] Complete the first action\n"
                "2. [REASON] Complete the second action\n"
                "3. [REASON] Do not execute the over-limit action"
            ),
            "STEP_RESULT: First action completed.",
            "STEP_RESULT: Second action completed.",
            "FINAL_ANSWER: Stopped at the configured step limit.",
        ]
    )
    strategy = PlanAndExecuteStrategy(max_steps=2)

    result = await strategy.execute(
        message="Complete the requested actions",
        tools=[],
        history=[],
        llm=llm,
    )

    assert result.is_ok()
    response = result.unwrap()
    assert response.message == "Stopped at the configured step limit."
    assert response.metadata["plan_steps"] == 2
    assert len(llm.messages) == 4
    assert "Do not execute the over-limit action" not in _prompt(llm.messages[-1])


async def test_max_steps_bounds_replanned_work_to_remaining_budget() -> None:
    llm = _SequenceLLM(
        [
            (
                "PLAN:\n"
                "1. [TOOL:lookup] Look up the requested record\n"
                "2. [REASON] Obsolete original follow-up\n"
                "3. [REASON] Outside the original step limit"
            ),
            'ACTION: lookup\nACTION_INPUT: {"query": "sample"}',
            (
                "PLAN:\n"
                "1. [REASON] Use the safe fallback value\n"
                "2. [REASON] Outside the remaining execution budget"
            ),
            "STEP_RESULT: The fallback value is available.",
            "FINAL_ANSWER: Completed within the configured step budget.",
        ]
    )
    strategy = PlanAndExecuteStrategy(max_steps=2, max_replans=1)

    result = await strategy.execute(
        message="Look up the sample record",
        tools=[_FailingLookupTool()],
        history=[],
        llm=llm,
    )

    assert result.is_ok()
    response = result.unwrap()
    assert response.message == "Completed within the configured step budget."
    assert response.metadata["replans"] == 1
    assert response.metadata["plan_steps"] == 2
    assert len(response.tool_calls) == 1
    assert len(llm.messages) == 5

    synthesis_prompt = _prompt(llm.messages[-1])
    assert "Obsolete original follow-up" not in synthesis_prompt
    assert "Outside the original step limit" not in synthesis_prompt
    assert "Outside the remaining execution budget" not in synthesis_prompt


async def test_unavailable_planned_tool_is_reported_as_failed() -> None:
    llm = _SequenceLLM(
        [
            "PLAN:\n1. [TOOL:missing] Read the requested record",
            'ACTION: \nACTION_INPUT: {"id": "sample"}',
            "FINAL_ANSWER: The requested tool was unavailable.",
        ]
    )
    strategy = PlanAndExecuteStrategy(max_steps=3, max_replans=0)

    result = await strategy.execute(
        message="Read the sample record",
        tools=[],
        history=[],
        llm=llm,
    )

    assert result.is_ok()
    response = result.unwrap()
    assert response.metadata["replans"] == 0
    assert len(response.tool_calls) == 1
    assert response.tool_calls[0].tool_name == "missing"
    assert response.tool_calls[0].error == "Unknown tool"

    synthesis_prompt = _prompt(llm.messages[-1])
    assert "Step 1 (failed)" in synthesis_prompt
    assert "Error: Unknown tool" in synthesis_prompt


async def test_empty_reasoning_result_is_failed_and_replanned() -> None:
    llm = _SequenceLLM(
        [
            (
                "PLAN:\n"
                "1. [REASON] Compute the requested result\n"
                "2. [REASON] Obsolete original follow-up"
            ),
            "STEP_RESULT:   ",
            "PLAN:\n1. [REASON] Use the safe fallback result",
            "STEP_RESULT: The fallback result is available.",
            "FINAL_ANSWER: Recovered after an empty reasoning result.",
        ]
    )
    strategy = PlanAndExecuteStrategy(max_steps=5, max_replans=1)

    result = await strategy.execute(
        message="Compute a value and report it",
        tools=[],
        history=[],
        llm=llm,
    )

    assert result.is_ok()
    response = result.unwrap()
    assert response.message == "Recovered after an empty reasoning result."
    assert response.metadata["replans"] == 1
    assert response.metadata["plan_steps"] == 2
    assert len(llm.messages) == 5

    synthesis_prompt = _prompt(llm.messages[-1])
    assert "Step 1 (failed)" in synthesis_prompt
    assert "Obsolete original follow-up" not in synthesis_prompt
    assert "Use the safe fallback result" in synthesis_prompt


async def test_reasoning_timeout_is_failed_and_replanned() -> None:
    llm = _ReasoningTimeoutLLM()
    strategy = PlanAndExecuteStrategy(
        max_steps=5,
        max_replans=1,
        llm_timeout=0.01,
    )

    result = await strategy.execute(
        message="Compute a value and report it",
        tools=[],
        history=[],
        llm=llm,
    )

    assert result.is_ok()
    response = result.unwrap()
    assert response.message == "Recovered after reasoning timeout."
    assert response.metadata["replans"] == 1
    assert response.metadata["plan_steps"] == 2
    assert llm.cancelled.is_set()
    assert len(llm.messages) == 5

    synthesis_prompt = _prompt(llm.messages[-1])
    assert "Step 1 (failed)" in synthesis_prompt
    assert "Obsolete original follow-up" not in synthesis_prompt
    assert "Use the safe fallback result" in synthesis_prompt
