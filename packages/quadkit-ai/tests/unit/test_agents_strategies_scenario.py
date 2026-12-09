"""Scenario tests: agents strategies (ReAct + Supervisor + adapter).

Covers the two self-contained reasoning strategies against fake LLMs,
tools, executors, and guard pipelines:

- ``ReActStrategy.execute`` — final-answer path, tool → final path,
  unknown tool, tool timeout, transient-error retries (with
  ``asyncio.sleep`` monkeypatched), retry exhaustion, non-transient
  errors, observation truncation, guard redaction/blocking,
  invalid-response nudges, max-iterations fallback, LLM
  None/error/timeout degradation, memory context, message building.
- ``SupervisorStrategy.execute`` — immediate final answer,
  delegate → final with executor wiring, delegation failure,
  unknown/invalid delegation nudges, max-delegations fallback,
  LLM degradation, extra tool merge, agent descriptions,
  parsing helpers (case-insensitive markers, thought fallback,
  same-line brace extraction), observation guard hook.
- ``AgentAsToolAdapter`` — name/description/schema, execute success,
  executor failure, empty message.

No real LLM, network, or storage is touched.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from quadkit.ai.agents.delegation.agent_tool import AgentAsToolAdapter
from quadkit.ai.agents.strategies.guard_hook import (
    ToolObservationBlockedError,
)
from quadkit.ai.agents.strategies.react import ReActStrategy
from quadkit.ai.agents.strategies.supervisor import SupervisorStrategy
from quadkit.contracts.ai.agents import AgentResponse
from quadkit.contracts.ai.llm import Completion
from quadkit.result import Err, Ok

FINAL = "THOUGHT: done\nFINAL_ANSWER: {answer}"


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


def _completion(content: str, *, prompt: int = 3, completion_tokens: int = 5):
    return Completion(
        content=content,
        model="gpt-5",
        usage={"prompt_tokens": prompt, "completion_tokens": completion_tokens},
        metadata={},
    )


class _FakeLLM:
    def __init__(self, responses: list | None = None, exc: Exception | None = None):
        self.responses = list(responses or [])
        self.exc = exc
        self.calls: list = []

    async def complete(self, messages, **kwargs):
        self.calls.append(list(messages))
        if self.exc is not None:
            raise self.exc
        if not self.responses:
            return Err("no queued response")
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return Ok(item)


class _FakeTool:
    def __init__(
        self,
        name: str = "search",
        result: object = "tool-result",
        exc: Exception | None = None,
        description: str = "Search things",
    ):
        self.name = name
        self.description = description
        self.parameters_schema = {"type": "object"}
        self._result = result
        self._exc = exc
        self.args_list: list[dict] = []

    async def execute(self, **kwargs):
        self.args_list.append(kwargs)
        if self._exc is not None:
            raise self._exc
        return self._result


class _FlakyTool:
    """Fails the first *failures* calls with *exc*, then succeeds."""

    def __init__(self, name: str, result: object, exc: Exception, failures: int):
        self.name = name
        self.description = "flaky"
        self.parameters_schema = {"type": "object"}
        self._result = result
        self._exc = exc
        self._failures = failures
        self.calls = 0

    async def execute(self, **kwargs):
        self.calls += 1
        if self.calls <= self._failures:
            raise self._exc
        return self._result


class _SleepTool:
    def __init__(self, name: str = "slow", delay: float = 5.0):
        import asyncio

        self.name = name
        self.description = "slow tool"
        self.parameters_schema = {"type": "object"}
        self._delay = delay
        self._asyncio = asyncio

    async def execute(self, **kwargs):
        await self._asyncio.sleep(self._delay)
        return "late"


class _FakeExecutor:
    def __init__(self, response: AgentResponse | None = None, error: object | None = None):
        self.response = response
        self.error = error
        self.calls: list[dict] = []

    async def run(self, *, agent, message, session_id=None, user_id=None, **kwargs):
        self.calls.append(
            {
                "agent": agent,
                "message": message,
                "session_id": session_id,
                "user_id": user_id,
            }
        )
        if self.error is not None:
            return Err(self.error)
        return Ok(self.response)


class _GuardPipeline:
    def __init__(self):
        self.input_results: list = []
        self.raise_on = False
        self.calls: list[dict] = []

    def set_input(self, result):
        self.input_results.append(result)

    async def check_input(self, content, *, messages=None, metadata=None):
        self.calls.append({"content": content, "metadata": metadata})
        if self.raise_on:
            raise RuntimeError("guard-down")
        return self.input_results.pop(0)


def _agg(blocked: bool = False, final_content: str | None = None, reason: str | None = None):
    return SimpleNamespace(
        blocked=blocked,
        blocking_result=SimpleNamespace(reason=reason) if reason else None,
        final_content=final_content,
    )


def _ok(value):
    return Ok(value)


def _sub_agent(name: str = "billing", prompt: str = "Billing specialist.") -> SimpleNamespace:
    return SimpleNamespace(
        name=name,
        system_prompt=prompt,
        temperature=0.7,
        memory=None,
        tools=None,
        guard_pipeline=None,
        strategy=None,
    )


def _response(message: str = "final", *, steps: int = 1, tokens: int = 0) -> AgentResponse:
    return AgentResponse(
        message=message,
        steps=[f"s{i}" for i in range(steps)],
        tool_calls=[],
        total_tokens=tokens,
        metadata={},
    )


# ---------------------------------------------------------------------------
# ReActStrategy
# ---------------------------------------------------------------------------


class TestReActFinalAnswer:
    async def test_immediate_final_answer(self):
        llm = _FakeLLM([_completion(FINAL.format(answer="42"))])
        strategy = ReActStrategy()
        result = await strategy.execute(
            "q", tools=[], history=[], llm=llm, system_prompt="base"
        )
        assert result.is_ok()
        response = result.unwrap()
        assert response.message == "42"
        assert response.total_tokens == 8
        assert response.prompt_tokens == 3
        assert response.completion_tokens == 5
        assert response.steps[0].action == "final_answer"
        assert response.metadata == {"strategy": "react", "iterations": 1}

    async def test_system_prompt_contains_tools_and_history(self):
        llm = _FakeLLM([_completion(FINAL.format(answer="ok"))])
        strategy = ReActStrategy()
        await strategy.execute(
            "q",
            tools=[_FakeTool(name="search")],
            history=[{"role": "user", "content": "old"}, {"role": "bogus", "content": "x"}],
            llm=llm,
            system_prompt="base",
        )
        first = llm.calls[0][0]
        assert first.role.name == "SYSTEM"
        assert first.content.startswith("base")
        assert "**search**: Search things" in first.content
        roles = [m.role.name for m in llm.calls[0]]
        assert roles == ["SYSTEM", "USER", "USER", "USER"]
        assert llm.calls[0][2].content == "x"  # bogus role -> USER
        assert llm.calls[0][3].content == "q"

    async def test_memory_context_appended(self):
        class _Memory:
            async def get_messages(self):
                return ["m1", "m2", "m3", "m4", "m5", "m6", "m7"]

        memory = _Memory()
        llm = _FakeLLM([_completion(FINAL.format(answer="ok"))])
        strategy = ReActStrategy()
        await strategy.execute("q", tools=[], history=[], llm=llm, memory=memory)
        system = llm.calls[0][0].content
        assert "Relevant context from memory" in system
        assert "m7" in system
        assert "m1" not in system  # only the last 5

    async def test_memory_failure_degrades(self):
        class _BoomMemory:
            async def get_messages(self):
                raise RuntimeError("memory-down")

        llm = _FakeLLM([_completion(FINAL.format(answer="ok"))])
        strategy = ReActStrategy()
        result = await strategy.execute(
            "q", tools=[], history=[], llm=llm, memory=_BoomMemory()
        )
        assert result.is_ok()
        assert "Relevant context" not in llm.calls[0][0].content


class TestReActToolLoop:
    async def test_tool_then_final(self):
        tool = _FakeTool(name="calc", result="7")
        llm = _FakeLLM(
            [
                _completion(
                    "THOUGHT: compute\nACTION: calc\n"
                    'ACTION_INPUT: {"a": 3}'
                ),
                _completion(FINAL.format(answer="the answer is 7")),
            ]
        )
        strategy = ReActStrategy()
        result = await strategy.execute("q", tools=[tool], history=[], llm=llm)
        assert result.is_ok()
        response = result.unwrap()
        assert response.message == "the answer is 7"
        tool_calls = response.tool_calls
        assert len(tool_calls) == 1
        record = tool_calls[0]
        assert record.succeeded
        assert record.result == "7"
        assert record.arguments == {"a": 3}
        assert tool.args_list == [{"a": 3}]
        assert response.steps[0].action == "calc"
        assert response.steps[0].observation == "7"
        # observation fed back as a user message
        fed = llm.calls[1][-1]
        assert fed.content == "OBSERVATION: 7"
        assert fed.role.name == "USER"

    async def test_unknown_tool_recorded_as_error(self):
        llm = _FakeLLM(
            [
                _completion(
                    "THOUGHT: try\nACTION: nothere\nACTION_INPUT: {}"
                ),
                _completion(FINAL.format(answer="done")),
            ]
        )
        strategy = ReActStrategy()
        result = await strategy.execute("q", tools=[], history=[], llm=llm)
        assert result.is_ok()
        response = result.unwrap()
        record = response.tool_calls[0]
        assert not record.succeeded
        assert record.error == "Unknown tool"
        assert "nothere" not in record.error
        assert response.steps[0].observation.startswith("Error: Unknown tool")

    async def test_tool_timeout_recorded(self):
        llm = _FakeLLM(
            [
                _completion("THOUGHT: t\nACTION: slow\nACTION_INPUT: {}"),
                _completion(FINAL.format(answer="done")),
            ]
        )
        strategy = ReActStrategy(tool_timeout=0.05)
        result = await strategy.execute(
            "q", tools=[_SleepTool(delay=5.0)], history=[], llm=llm
        )
        assert result.is_ok()
        record = result.unwrap().tool_calls[0]
        assert not record.succeeded
        assert "timed out after 0.05s" in record.error

    async def test_transient_error_retries_then_succeeds(self, monkeypatch):
        sleeps: list[float] = []

        async def _fake_sleep(value):
            sleeps.append(value)

        monkeypatch.setattr("asyncio.sleep", _fake_sleep)
        tool = _FlakyTool("flaky", "recovered", ConnectionError("net-down"), 1)
        llm = _FakeLLM(
            [
                _completion("THOUGHT: t\nACTION: flaky\nACTION_INPUT: {}"),
                _completion(FINAL.format(answer="done")),
            ]
        )
        strategy = ReActStrategy()
        result = await strategy.execute("q", tools=[tool], history=[], llm=llm)
        assert result.is_ok()
        record = result.unwrap().tool_calls[0]
        assert record.succeeded
        assert record.result == "recovered"
        assert tool.calls == 2
        assert sleeps == [1.0]

    async def test_transient_error_exhausts_retries(self, monkeypatch):
        sleeps: list[float] = []

        async def _fake_sleep(value):
            sleeps.append(value)

        monkeypatch.setattr("asyncio.sleep", _fake_sleep)
        tool = _FlakyTool("flaky", "never", OSError("down"), 10)
        llm = _FakeLLM(
            [
                _completion("THOUGHT: t\nACTION: flaky\nACTION_INPUT: {}"),
                _completion(FINAL.format(answer="done")),
            ]
        )
        strategy = ReActStrategy(tool_max_retries=3)
        result = await strategy.execute("q", tools=[tool], history=[], llm=llm)
        assert result.is_ok()
        record = result.unwrap().tool_calls[0]
        assert not record.succeeded
        assert "failed after 3 retries" in record.error
        assert tool.calls == 3
        assert sleeps == [1.0, 2.0]

    async def test_non_transient_error_does_not_retry(self, monkeypatch):
        sleeps: list[float] = []

        async def _fake_sleep(value):
            sleeps.append(value)

        monkeypatch.setattr("asyncio.sleep", _fake_sleep)
        tool = _FlakyTool("bad", "never", ValueError("bad-arg"), 10)
        llm = _FakeLLM(
            [
                _completion("THOUGHT: t\nACTION: bad\nACTION_INPUT: {}"),
                _completion(FINAL.format(answer="done")),
            ]
        )
        strategy = ReActStrategy()
        result = await strategy.execute("q", tools=[tool], history=[], llm=llm)
        assert result.is_ok()
        record = result.unwrap().tool_calls[0]
        assert not record.succeeded
        assert record.error == "Tool execution failed (ValueError)"
        assert "bad" not in record.error
        assert "bad-arg" not in record.error
        assert tool.calls == 1
        assert sleeps == []

    async def test_observation_truncated(self):
        long_result = "x" * 25
        llm = _FakeLLM(
            [
                _completion("THOUGHT: t\nACTION: big\nACTION_INPUT: {}"),
                _completion(FINAL.format(answer="done")),
            ]
        )
        strategy = ReActStrategy(observation_max_chars=10)
        result = await strategy.execute(
            "q", tools=[_FakeTool("big", long_result)], history=[], llm=llm
        )
        assert result.is_ok()
        observation = result.unwrap().steps[0].observation
        assert observation.endswith("\n[TRUNCATED]")
        assert len(observation) <= 10 + len("\n[TRUNCATED]")

    async def test_guard_redacts_observation(self):
        pipeline = _GuardPipeline()
        pipeline.set_input(_ok(_agg(final_content="redacted")))
        llm = _FakeLLM(
            [
                _completion("THOUGHT: t\nACTION: search\nACTION_INPUT: {}"),
                _completion(FINAL.format(answer="done")),
            ]
        )
        strategy = ReActStrategy()
        result = await strategy.execute(
            "q",
            tools=[_FakeTool("search", "secret data")],
            history=[],
            llm=llm,
            guard_pipeline=pipeline,
        )
        assert result.is_ok()
        assert result.unwrap().steps[0].observation == "redacted"
        assert pipeline.calls[0]["metadata"]["source"] == "tool_observation"

    async def test_guard_blocked_observation_propagates(self):
        pipeline = _GuardPipeline()
        pipeline.set_input(_ok(_agg(blocked=True, reason="leak")))
        llm = _FakeLLM(
            [_completion("THOUGHT: t\nACTION: search\nACTION_INPUT: {}")]
        )
        strategy = ReActStrategy()
        with pytest.raises(ToolObservationBlockedError):
            await strategy.execute(
                "q",
                tools=[_FakeTool("search", "secret")],
                history=[],
                llm=llm,
                guard_pipeline=pipeline,
            )


class TestReActDegradation:
    async def test_invalid_response_nudges_then_final(self):
        llm = _FakeLLM(
            [
                _completion("I am just chatting without any markers"),
                _completion(FINAL.format(answer="ok now")),
            ]
        )
        strategy = ReActStrategy()
        result = await strategy.execute("q", tools=[], history=[], llm=llm)
        assert result.is_ok()
        response = result.unwrap()
        assert response.message == "ok now"
        assert response.metadata["iterations"] == 2
        assert response.steps[0].observation == (
            "[No valid action detected — retrying]"
        )
        # nudge message appended before the second LLM call
        assert llm.calls[1][-1].content.startswith(
            "Your response did not contain a valid ACTION"
        )

    async def test_max_iterations_fallback(self):
        llm = _FakeLLM(
            [
                _completion("THOUGHT: t\nACTION: search\nACTION_INPUT: {}"),
                _completion("THOUGHT: t\nACTION: search\nACTION_INPUT: {}"),
            ]
        )
        strategy = ReActStrategy(max_iterations=2)
        result = await strategy.execute(
            "q", tools=[_FakeTool("search", "r")], history=[], llm=llm
        )
        assert result.is_ok()
        response = result.unwrap()
        assert response.message == "[Max iterations reached] r"
        assert response.metadata["max_iterations_reached"] is True
        assert len(response.tool_calls) == 2

    async def test_llm_err_result_short_circuits(self):
        llm = _FakeLLM([])  # returns Err("no queued response")
        strategy = ReActStrategy()
        result = await strategy.execute("q", tools=[], history=[], llm=llm)
        assert result.is_err()
        assert (
            result.unwrap_err().message
        ) == "LLM returned empty response at iteration 1"

    async def test_llm_exception_short_circuits(self):
        llm = _FakeLLM(exc=RuntimeError("llm-down"))
        strategy = ReActStrategy()
        result = await strategy.execute("q", tools=[], history=[], llm=llm)
        assert result.is_err()
        assert (
            result.unwrap_err().message
        ) == "LLM returned empty response at iteration 1"

    async def test_llm_timeout_short_circuits(self):
        import asyncio

        class _SlowLLM:
            async def complete(self, messages, **kwargs):
                await asyncio.sleep(0.3)
                return Ok(_completion("late"))

        strategy = ReActStrategy(timeout=0.05)
        result = await strategy.execute("q", tools=[], history=[], llm=_SlowLLM())
        assert result.is_err()
        assert (
            result.unwrap_err().message
        ) == "LLM returned empty response at iteration 1"


# ---------------------------------------------------------------------------
# SupervisorStrategy
# ---------------------------------------------------------------------------


class TestSupervisorFlow:
    def _strategy(self, executor, *, max_delegations=3):
        return SupervisorStrategy(
            sub_agents={"billing": _sub_agent("billing")},
            executor=executor,
            max_delegations=max_delegations,
        )

    async def test_immediate_final_answer(self):
        executor = _FakeExecutor()
        strategy = self._strategy(executor)
        llm = _FakeLLM([_completion(FINAL.format(answer="done"))])
        result = await strategy.execute("q", tools=[], history=[], llm=llm)
        assert result.is_ok()
        response = result.unwrap()
        assert response.message == "done"
        assert executor.calls == []
        assert response.metadata == {
            "strategy": "supervisor",
            "delegations": 1,
            "agents_used": [],
        }

    async def test_delegate_then_final(self):
        executor = _FakeExecutor(response=_response("sub-answer"))
        strategy = self._strategy(executor)
        llm = _FakeLLM(
            [
                _completion(
                    "THOUGHT: ask billing\n"
                    "ACTION: delegate_to_billing\n"
                    'ACTION_INPUT: {"message": "task-1"}'
                ),
                _completion(FINAL.format(answer="synthesized")),
            ]
        )
        result = await strategy.execute("q", tools=[], history=[], llm=llm)
        assert result.is_ok()
        response = result.unwrap()
        assert response.message == "synthesized"
        assert response.metadata["agents_used"] == ["delegate_to_billing"]
        assert len(executor.calls) == 1
        call = executor.calls[0]
        assert call["agent"].name == "billing"
        assert call["message"] == "task-1"
        assert call["session_id"] is None
        assert call["user_id"] is None
        record = response.tool_calls[0]
        assert record.result == "sub-answer"
        # observation fed back with the agent display name
        fed = llm.calls[1][-1]
        assert fed.content == "OBSERVATION from billing: sub-answer"
        assert response.steps[0].action == "delegate_to_billing"
        assert response.steps[0].observation == "sub-answer"

    async def test_delegation_failure_becomes_observation(self):
        executor = _FakeExecutor(error="billing-down")
        strategy = self._strategy(executor)
        llm = _FakeLLM(
            [
                _completion(
                    "THOUGHT: ask\nACTION: delegate_to_billing\n"
                    'ACTION_INPUT: {"message": "task"}'
                ),
                _completion(FINAL.format(answer="done")),
            ]
        )
        result = await strategy.execute("q", tools=[], history=[], llm=llm)
        assert result.is_ok()
        observation = result.unwrap().steps[0].observation
        assert "Delegation to 'billing' failed" in observation

    async def test_unknown_delegation_nudges(self):
        executor = _FakeExecutor(response=_response("x"))
        strategy = self._strategy(executor)
        llm = _FakeLLM(
            [
                _completion(
                    "THOUGHT: who?\nACTION: delegate_to_ghost\n"
                    'ACTION_INPUT: {"message": "x"}'
                ),
                _completion(FINAL.format(answer="done")),
            ]
        )
        result = await strategy.execute("q", tools=[], history=[], llm=llm)
        assert result.is_ok()
        response = result.unwrap()
        assert response.steps[0].observation == (
            "[No valid delegation or final answer detected]"
        )
        assert executor.calls == []
        assert llm.calls[1][-1].content.startswith(
            "Your response did not contain a valid delegation"
        )

    async def test_no_action_nudges(self):
        executor = _FakeExecutor(response=_response("x"))
        strategy = self._strategy(executor)
        llm = _FakeLLM(
            [
                _completion("just thinking out loud"),
                _completion(FINAL.format(answer="done")),
            ]
        )
        result = await strategy.execute("q", tools=[], history=[], llm=llm)
        assert result.is_ok()
        assert result.unwrap().steps[0].action is None

    async def test_extra_tools_merged_into_action_space(self):
        executor = _FakeExecutor(response=_response("x"))
        strategy = self._strategy(executor)
        extra = _FakeTool(name="weather", result="sunny")
        llm = _FakeLLM(
            [
                _completion(
                    "THOUGHT: check\nACTION: weather\nACTION_INPUT: {}"
                ),
                _completion(FINAL.format(answer="done")),
            ]
        )
        result = await strategy.execute(
            "q", tools=[extra], history=[], llm=llm
        )
        assert result.is_ok()
        record = result.unwrap().tool_calls[0]
        assert record.tool_name == "weather"
        assert record.result == "sunny"
        assert extra.args_list == [{}]

    async def test_max_delegations_fallback(self):
        executor = _FakeExecutor(response=_response("again"))
        strategy = self._strategy(executor, max_delegations=2)
        delegate = (
            "THOUGHT: ask\nACTION: delegate_to_billing\n"
            'ACTION_INPUT: {"message": "t"}'
        )
        llm = _FakeLLM([_completion(delegate), _completion(delegate)])
        result = await strategy.execute("q", tools=[], history=[], llm=llm)
        assert result.is_ok()
        response = result.unwrap()
        assert response.message == "[Max delegations reached] again"
        assert response.metadata["max_delegations_reached"] is True
        assert len(executor.calls) == 2

    async def test_llm_failure_short_circuits(self):
        executor = _FakeExecutor(response=_response("x"))
        strategy = self._strategy(executor)
        llm = _FakeLLM([])
        result = await strategy.execute("q", tools=[], history=[], llm=llm)
        assert result.is_err()
        assert (
            result.unwrap_err().message
        ) == "Supervisor LLM returned empty response at delegation 1"

    async def test_system_prompt_contains_agent_descriptions(self):
        executor = _FakeExecutor(response=_response("x"))
        strategy = self._strategy(executor)
        llm = _FakeLLM([_completion(FINAL.format(answer="done"))])
        await strategy.execute(
            "q", tools=[], history=[], llm=llm, system_prompt="base"
        )
        system = llm.calls[0][0].content
        assert system.startswith("base")
        assert "- **delegate_to_billing**: " in system
        assert "Delegate task to 'billing'" in system

    async def test_guard_blocked_observation_propagates(self):
        pipeline = _GuardPipeline()
        pipeline.set_input(_ok(_agg(blocked=True, reason="leak")))
        executor = _FakeExecutor(response=_response("sub"))
        strategy = self._strategy(executor)
        llm = _FakeLLM(
            [
                _completion(
                    "THOUGHT: ask\nACTION: delegate_to_billing\n"
                    'ACTION_INPUT: {"message": "t"}'
                )
            ]
        )
        with pytest.raises(ToolObservationBlockedError):
            await strategy.execute(
                "q",
                tools=[],
                history=[],
                llm=llm,
                guard_pipeline=pipeline,
            )


class TestSupervisorParsing:
    @staticmethod
    def _strategy():
        return SupervisorStrategy(
            sub_agents={"a": _sub_agent("a")},
            executor=_FakeExecutor(),
        )

    def test_extract_thought_fallback_first_line(self):
        strategy = self._strategy()
        text = "just the first line\nmore"
        assert strategy._extract_thought(text) == "just the first line"  # noqa: SLF001

    def test_extract_thought_truncates_long_first_line(self):
        strategy = self._strategy()
        assert strategy._extract_thought("x" * 500) == "x" * 200  # noqa: SLF001

    def test_extract_final_answer_case_insensitive(self):
        strategy = self._strategy()
        assert (
            strategy._extract_final_answer("final_answer: lower works")  # noqa: SLF001
            == "lower works"
        )
        assert strategy._extract_final_answer("no marker") is None  # noqa: SLF001

    def test_extract_tool_call_valid_json(self):
        strategy = self._strategy()
        name, args = strategy._extract_tool_call(  # noqa: SLF001
            'THOUGHT: t\nACTION: delegate_to_a\nACTION_INPUT: {"message": "m"}'
        )
        assert name == "delegate_to_a"
        assert args == {"message": "m"}

    def test_extract_tool_call_invalid_json_yields_empty_args(self):
        strategy = self._strategy()
        name, args = strategy._extract_tool_call(  # noqa: SLF001
            "ACTION: delegate_to_a\nACTION_INPUT: {not json"
        )
        assert name == "delegate_to_a"
        assert args == {}

    def test_build_messages_unknown_role_falls_back_to_user(self):
        messages = SupervisorStrategy._build_messages(  # noqa: SLF001
            "q", [{"role": "bogus", "content": "x"}], "sys"
        )
        assert [m.role.name for m in messages] == ["SYSTEM", "USER", "USER"]


# ---------------------------------------------------------------------------
# AgentAsToolAdapter
# ---------------------------------------------------------------------------


class TestAgentAsToolAdapter:
    def test_name_description_schema(self):
        agent = _sub_agent("billing", prompt="B" * 250)
        adapter = AgentAsToolAdapter(agent=agent, executor=_FakeExecutor())
        assert adapter.name == "delegate_to_billing"
        assert adapter.description.startswith("Delegate task to 'billing': B")
        assert adapter.description.endswith("…")  # truncated at 200 chars
        schema = adapter.parameters_schema
        assert schema["required"] == ["message"]
        assert "billing" in schema["properties"]["message"]["description"]

    async def test_execute_success_returns_message(self):
        executor = _FakeExecutor(response=_response("agent-said"))
        adapter = AgentAsToolAdapter(
            agent=_sub_agent(), executor=executor, session_id="s-9", user_id="u-9"
        )
        result = await adapter.execute(message="task")
        assert result == "agent-said"
        call = executor.calls[0]
        assert call["message"] == "task"
        assert call["session_id"] == "s-9"
        assert call["user_id"] == "u-9"

    async def test_execute_failure_returns_description(self):
        executor = _FakeExecutor(error="down")
        adapter = AgentAsToolAdapter(agent=_sub_agent(), executor=executor)
        result = await adapter.execute(message="task")
        assert "Delegation to 'billing' failed" in result

    async def test_execute_empty_message_short_circuits(self):
        executor = _FakeExecutor()
        adapter = AgentAsToolAdapter(agent=_sub_agent(), executor=executor)
        assert await adapter.execute() == (
            "Error: No message provided for delegation."
        )
        assert executor.calls == []
