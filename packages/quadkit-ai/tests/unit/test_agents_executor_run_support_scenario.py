"""Scenario tests: agents executor pipeline stages (``run_support.py``).

Covers every private stage helper of :meth:`AgentExecutorImpl.run` by
driving them with a duck-typed executor stand-in and fake
collaborators (governance, guard pipeline, session manager, working
memory, legacy memory, skill registry, tracer, cost estimator, and a
recording strategy):

- ``check_request_governance`` — allow/deny/error paths.
- ``check_input_guard`` / ``check_output_guard`` — pass/redact,
  blocked (with/without reason), pipeline failure, evaluation error.
- ``resume_session`` — resume, create-on-miss, degradation.
- ``assemble_history`` — working memory preferred, legacy fallback,
  degradation.
- ``merge_skill_tools`` — in-place schema merge, degradation.
- ``execute_strategy`` — ok with span attributes, ok without span,
  AgentError/other errors, guard-blocked observation errors,
  strategy call-shape verification.
- ``persist_conversation`` — working memory entries, session turns
  (tool-call mapping), legacy ``add`` / ``add_message`` shapes,
  degradation.
- ``track_cost`` — estimator + governance wiring, degradation.
- ``datetime_now_utc``.

No real LLM, network, or storage is touched.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

from quadkit.ai.agents.exceptions import BudgetExceededError
from quadkit.ai.agents.executor import run_support
from quadkit.ai.agents.strategies.guard_hook import (
    ToolObservationBlockedError,
    ToolObservationGuardError,
)
from quadkit.contracts.ai.agents import AgentError, AgentResponse
from quadkit.contracts.ai.llm import ChatMessage, Role

AGENT = SimpleNamespace(
    name="test-agent",
    system_prompt="You are helpful.",
    temperature=0.3,
    memory=None,
)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class _Metrics:
    def __init__(self) -> None:
        self.denied: list[str] = []
        self.errors: list[tuple[str, str]] = []

    def record_governance_denied(self, agent: str) -> None:
        self.denied.append(agent)

    def record_error(self, agent: str, error_type: str) -> None:
        self.errors.append((agent, error_type))


class _Span:
    def __init__(self) -> None:
        self.attributes: dict[str, object] = {}

    def set_attribute(self, key: str, value: object) -> None:
        self.attributes[key] = value


class _Tracer:
    def __init__(self, with_span: bool = True) -> None:
        self.span = _Span() if with_span else None
        self.calls: list[tuple[str, str, object]] = []

    def trace_execution(self, name: str, message: str, session_id: object):
        self.calls.append((name, message, session_id))
        span = self.span

        @asynccontextmanager
        async def _cm():
            yield span

        return _cm()


class _Governance:
    def __init__(self, allowed: bool = True, raises: bool = False) -> None:
        self.allowed = allowed
        self.raises = raises
        self.checks: list[dict[str, object]] = []
        self.cost_calls: list[dict[str, object]] = []

    async def check_request(
        self, *, model: str, provider: str, user_id: str | None
    ) -> bool:
        if self.raises:
            raise RuntimeError("governance-down")
        self.checks.append(
            {"model": model, "provider": provider, "user_id": user_id}
        )
        return self.allowed

    async def track_cost(self, *, cost: float, model: str, user_id: str | None):
        self.cost_calls.append(
            {"cost": cost, "model": model, "user_id": user_id}
        )


class _CostEstimator:
    def __init__(self, cost: float = 0.42, raises: bool = False) -> None:
        self.cost = cost
        self.raises = raises
        self.calls: list[dict[str, object]] = []

    def estimate_cost(
        self,
        *,
        model: str,
        total_tokens: int,
        provider: str | None = None,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
    ) -> float:
        if self.raises:
            raise RuntimeError("estimator-down")
        self.calls.append(
            {
                "model": model,
                "total_tokens": total_tokens,
                "provider": provider,
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
            }
        )
        return self.cost


class _GuardPipeline:
    def __init__(self) -> None:
        self.input_results: list[object] = []
        self.output_results: list[object] = []
        self.input_calls: list[dict[str, object]] = []
        self.output_calls: list[dict[str, object]] = []
        self.raise_on: set[str] = set()

    def set_input(self, result: object) -> None:
        self.input_results.append(result)

    def set_output(self, result: object) -> None:
        self.output_results.append(result)

    async def check_input(self, content, *, messages=None, metadata=None):
        self.input_calls.append({"content": content, "metadata": metadata})
        if "input" in self.raise_on:
            raise RuntimeError("guard-down")
        return self.input_results.pop(0)

    async def check_output(
        self, content, *, original_input=None, metadata=None
    ):
        self.output_calls.append(
            {"content": content, "original_input": original_input}
        )
        if "output" in self.raise_on:
            raise RuntimeError("guard-down")
        return self.output_results.pop(0)


class _SessionManager:
    def __init__(self) -> None:
        self.resume_results: list[object] = []
        self.created: list[dict[str, object]] = []
        self.turns: list[tuple[str, object]] = []
        self.raise_on: set[str] = set()

    def set_resume(self, state: object) -> None:
        self.resume_results.append(state)

    async def resume(self, session_id: str):
        if "resume" in self.raise_on:
            raise RuntimeError("session-down")
        return self.resume_results.pop(0) if self.resume_results else None

    async def create(self, *, user_id: str, metadata: dict):
        self.created.append({"user_id": user_id, "metadata": metadata})
        return SimpleNamespace(session_id="new-session", turn_count=0)

    async def add_turn(self, session_id: str, turn: object):
        self.turns.append((session_id, turn))


class _WorkingMemory:
    def __init__(self) -> None:
        self.entries: list[object] = []
        self.added: list[object] = []
        self.raise_on: set[str] = set()

    def set_entries(self, entries: list[object]) -> None:
        self.entries = entries

    async def assemble(
        self,
        *,
        query: str,
        token_budget: int,
        owner_id: str,
        session_id: str | None,
    ):
        if "assemble" in self.raise_on:
            raise RuntimeError("memory-down")
        self.last_assemble = {
            "query": query,
            "token_budget": token_budget,
            "owner_id": owner_id,
            "session_id": session_id,
        }
        return self.entries

    async def add(self, entry: object) -> None:
        if "add" in self.raise_on:
            raise RuntimeError("memory-down")
        self.added.append(entry)


class _LegacyMemory:
    def __init__(self) -> None:
        self.messages: list[object] = []
        self.add_calls: list[tuple[str, str]] = []
        self.add_message_calls: list[object] = []
        self.raise_on: set[str] = set()

    async def get_messages(self):
        if "get_messages" in self.raise_on:
            raise RuntimeError("memory-down")
        return self.messages

    async def add(self, role: str, content: str) -> None:
        if "add" in self.raise_on:
            raise RuntimeError("memory-down")
        self.add_calls.append((role, content))

    async def add_message(self, message: object) -> None:
        if "add_message" in self.raise_on:
            raise RuntimeError("memory-down")
        self.add_message_calls.append(message)


class _LegacyMemoryNoGetMessages:
    """Legacy memory without ``get_messages`` (add-only shape)."""

    def __init__(self) -> None:
        self.add_calls: list[tuple[str, str]] = []
        self.raise_on: set[str] = set()

    async def add(self, role: str, content: str) -> None:
        if "add" in self.raise_on:
            raise RuntimeError("memory-down")
        self.add_calls.append((role, content))


class _LegacyMemoryAddMessageOnly:
    """Legacy memory exposing only ``add_message`` (no ``add``)."""

    def __init__(self) -> None:
        self.add_message_calls: list[object] = []
        self.raise_on: set[str] = set()

    async def add_message(self, message: object) -> None:
        if "add_message" in self.raise_on:
            raise RuntimeError("memory-down")
        self.add_message_calls.append(message)


class _SkillRegistry:
    def __init__(self, schemas: list | None = None, raises: bool = False) -> None:
        self.schemas = schemas or []
        self.raises = raises

    def get_schemas(self) -> list:
        if self.raises:
            raise RuntimeError("skills-down")
        return list(self.schemas)


class _Strategy:
    def __init__(self, result: object | None = None, exc: Exception | None = None):
        self.result = result
        self.exc = exc
        self.kwargs: dict[str, object] = {}

    async def execute(self, **kwargs):
        self.kwargs = kwargs
        if self.exc is not None:
            raise self.exc
        return self.result


def _self(**attrs: object) -> SimpleNamespace:
    """Executor stand-in exposing the private attributes the stages use."""
    base = SimpleNamespace(
        _governance=None,
        _llm=SimpleNamespace(model="gpt-5", provider="openai"),
        _metrics=_Metrics(),
        _publish_event=None,  # replaced below (async, needs per-instance list)
        _session_manager=None,
        _working_memory=None,
        _memory=None,
        _skill_registry=None,
        _tracer=_Tracer(),
        _cost_estimator=None,
        _event_bus=None,
        _events=[],
    )

    async def _publish_event(name: str, data: dict) -> None:
        base._events.append((name, data))

    base._publish_event = _publish_event
    for key, value in attrs.items():
        setattr(base, key, value)
    return base


def _response(
    message: str = "hello",
    *,
    steps: int = 1,
    tokens: int = 11,
    tool_calls: list | None = None,
) -> AgentResponse:
    return AgentResponse(
        message=message,
        steps=[f"step-{i}" for i in range(steps)],
        tool_calls=tool_calls or [],
        total_tokens=tokens,
        prompt_tokens=tokens // 2,
        completion_tokens=tokens - tokens // 2,
        metadata={},
    )


def _ok(value: object):
    from quadkit.result import Ok

    return Ok(value)


def _err(value: object):
    from quadkit.result import Err

    return Err(value)


def _agg(blocked: bool = False, final_content: str = "", reason: str | None = None):
    return SimpleNamespace(
        blocked=blocked,
        blocking_result=SimpleNamespace(reason=reason) if reason else None,
        final_content=final_content,
    )


# ---------------------------------------------------------------------------
# check_request_governance
# ---------------------------------------------------------------------------


class TestCheckRequestGovernance:
    async def test_no_governance_returns_none(self):
        ex = _self()
        assert (
            await run_support.check_request_governance(ex, AGENT, "u-1")
            is None
        )

    async def test_allowed_returns_none(self):
        governance = _Governance(allowed=True)
        ex = _self(_governance=governance)
        assert (
            await run_support.check_request_governance(ex, AGENT, "u-1")
            is None
        )
        assert governance.checks == [
            {"model": "gpt-5", "provider": "openai", "user_id": "u-1"}
        ]

    async def test_denied_returns_budget_error_with_side_effects(self):
        governance = _Governance(allowed=False)
        ex = _self(_governance=governance)
        result = await run_support.check_request_governance(ex, AGENT, "u-1")
        assert result is not None
        assert result.is_err()
        assert isinstance(result.unwrap_err(), BudgetExceededError)
        assert ex._metrics.denied == ["test-agent"]
        assert ex._events == [
            (
                "AgentExecutionFailed",
                {
                    "agent_name": "test-agent",
                    "error": "Governance denied",
                    "error_type": "BudgetExceededError",
                },
            )
        ]

    async def test_governance_error_degrades_to_none(self):
        governance = _Governance(raises=True)
        ex = _self(_governance=governance)
        assert (
            await run_support.check_request_governance(ex, AGENT, "u-1")
            is None
        )
        assert ex._events == []


# ---------------------------------------------------------------------------
# check_input_guard
# ---------------------------------------------------------------------------


class TestCheckInputGuard:
    async def test_no_pipeline_passthrough(self):
        ex = _self()
        assert await run_support.check_input_guard(
            ex, AGENT, None, "hi", "s-1", "u-1"
        ) == (None, "hi")

    async def test_pass_returns_final_content(self):
        pipeline = _GuardPipeline()
        pipeline.set_input(_ok(_agg(final_content="sanitized")))
        ex = _self()
        err, message = await run_support.check_input_guard(
            ex, AGENT, pipeline, "raw", "s-1", "u-1"
        )
        assert err is None
        assert message == "sanitized"
        assert pipeline.input_calls == [
            {
                "content": "raw",
                "metadata": {"session_id": "s-1", "user_id": "u-1"},
            }
        ]

    async def test_blocked_with_reason(self):
        pipeline = _GuardPipeline()
        pipeline.set_input(_ok(_agg(blocked=True, reason="injection")))
        ex = _self()
        err, _ = await run_support.check_input_guard(
            ex, AGENT, pipeline, "raw", None, None
        )
        assert err is not None
        assert err.is_err()
        error = err.unwrap_err()
        assert error.message == "Input blocked by security guards"
        assert "injection" not in error.message

    async def test_blocked_without_reason_uses_default(self):
        pipeline = _GuardPipeline()
        pipeline.set_input(_ok(_agg(blocked=True)))
        ex = _self()
        err, _ = await run_support.check_input_guard(
            ex, AGENT, pipeline, "raw", None, None
        )
        assert err.unwrap_err().message == "Input blocked by security guards"

    async def test_pipeline_error_short_circuits(self):
        pipeline = _GuardPipeline()
        pipeline.set_input(_err("boom"))
        ex = _self()
        err, message = await run_support.check_input_guard(
            ex, AGENT, pipeline, "raw", None, None
        )
        error = err.unwrap_err()
        assert error.message == "Input safety checks are temporarily unavailable."
        assert error.details == {"error_type": "str"}
        assert "boom" not in error.message
        assert message == "raw"

    async def test_evaluation_exception_wrapped_with_cause(self):
        pipeline = _GuardPipeline()
        pipeline.set_input(_ok(_agg()))
        pipeline.raise_on.add("input")
        ex = _self()
        err, message = await run_support.check_input_guard(
            ex, AGENT, pipeline, "raw", None, None
        )
        error = err.unwrap_err()
        assert error.message == "Input safety checks are temporarily unavailable."
        assert error.details == {"error_type": "RuntimeError"}
        assert error.cause is None
        assert message == "raw"


# ---------------------------------------------------------------------------
# resume_session
# ---------------------------------------------------------------------------


class TestResumeSession:
    async def test_no_session_manager_returns_input(self):
        ex = _self()
        assert (
            await run_support.resume_session(ex, AGENT, "s-1", "u-1")
            == "s-1"
        )
        assert (
            await run_support.resume_session(ex, AGENT, None, "u-1") is None
        )

    async def test_resume_returns_existing_state(self):
        manager = _SessionManager()
        manager.set_resume(SimpleNamespace(turn_count=3))
        ex = _self(_session_manager=manager)
        assert (
            await run_support.resume_session(ex, AGENT, "s-1", "u-1")
            == "s-1"
        )
        assert manager.created == []

    async def test_resume_miss_creates_when_user_present(self):
        manager = _SessionManager()
        manager.set_resume(None)
        ex = _self(_session_manager=manager)
        assert (
            await run_support.resume_session(ex, AGENT, "s-1", "u-1")
            == "new-session"
        )
        assert manager.created == [
            {"user_id": "u-1", "metadata": {"agent": "test-agent"}}
        ]

    async def test_resume_miss_without_user_keeps_id(self):
        manager = _SessionManager()
        manager.set_resume(None)
        ex = _self(_session_manager=manager)
        assert (
            await run_support.resume_session(ex, AGENT, "s-1", None) == "s-1"
        )
        assert manager.created == []

    async def test_resume_error_degrades(self):
        manager = _SessionManager()
        manager.raise_on.add("resume")
        ex = _self(_session_manager=manager)
        assert (
            await run_support.resume_session(ex, AGENT, "s-1", "u-1")
            == "s-1"
        )


# ---------------------------------------------------------------------------
# assemble_history
# ---------------------------------------------------------------------------


class TestAssembleHistory:
    async def test_no_memory_sources_empty(self):
        ex = _self()
        assert (
            await run_support.assemble_history(ex, "q", "s-1", "u-1") == []
        )

    async def test_working_memory_assembles_chat_messages(self):
        memory = _WorkingMemory()
        memory.set_entries(
            [
                SimpleNamespace(role="user", content="first"),
                SimpleNamespace(role="assistant", content="second"),
            ]
        )
        ex = _self(_working_memory=memory)
        history = await run_support.assemble_history(
            ex, "q", "s-1", "u-1"
        )
        assert [m.content for m in history] == ["first", "second"]
        assert [m.role.name for m in history] == ["USER", "ASSISTANT"]
        assert memory.last_assemble == {
            "query": "q",
            "token_budget": 4096,
            "owner_id": "u-1",
            "session_id": "s-1",
        }

    async def test_working_memory_error_degrades(self):
        memory = _WorkingMemory()
        memory.raise_on.add("assemble")
        ex = _self(_working_memory=memory)
        assert (
            await run_support.assemble_history(ex, "q", "s-1", "u-1") == []
        )

    async def test_working_memory_owner_fallback_chain(self):
        memory = _WorkingMemory()
        memory.set_entries([])
        ex = _self(_working_memory=memory)
        await run_support.assemble_history(ex, "q", "s-1", None)
        assert memory.last_assemble["owner_id"] == "s-1"
        await run_support.assemble_history(ex, "q", None, None)
        assert memory.last_assemble["owner_id"] == "anonymous"

    async def test_legacy_memory_with_session(self):
        memory = _LegacyMemory()
        memory.messages = [SimpleNamespace(role="assistant", content="old")]
        ex = _self(_memory=memory)
        history = await run_support.assemble_history(
            ex, "q", "s-1", None
        )
        assert [m.content for m in history] == ["old"]
        assert history[0].role.name == "ASSISTANT"

    async def test_legacy_memory_without_session_skipped(self):
        memory = _LegacyMemory()
        memory.messages = [SimpleNamespace(role="user", content="old")]
        ex = _self(_memory=memory)
        assert await run_support.assemble_history(ex, "q", None, None) == []

    async def test_legacy_memory_without_get_messages_skipped(self):
        memory = _LegacyMemoryNoGetMessages()
        ex = _self(_memory=memory)
        assert await run_support.assemble_history(ex, "q", "s-1", None) == []

    async def test_legacy_memory_error_degrades(self):
        memory = _LegacyMemory()
        memory.raise_on.add("get_messages")
        ex = _self(_memory=memory)
        assert (
            await run_support.assemble_history(ex, "q", "s-1", None) == []
        )


# ---------------------------------------------------------------------------
# merge_skill_tools
# ---------------------------------------------------------------------------


class TestMergeSkillTools:
    async def test_no_registry_no_change(self):
        ex = _self()
        tools: list = []
        await run_support.merge_skill_tools(ex, tools)
        assert tools == []

    async def test_schemas_merged_in_place(self):
        ex = _self(_skill_registry=_SkillRegistry([{"name": "skill"}]))
        tools = [{"name": "base"}]
        await run_support.merge_skill_tools(ex, tools)
        assert tools == [{"name": "base"}, {"name": "skill"}]

    async def test_registry_error_degrades(self):
        ex = _self(_skill_registry=_SkillRegistry(raises=True))
        tools: list = []
        await run_support.merge_skill_tools(ex, tools)
        assert tools == []


# ---------------------------------------------------------------------------
# execute_strategy
# ---------------------------------------------------------------------------


class TestExecuteStrategy:
    async def test_ok_result_sets_span_attributes(self):
        tracer = _Tracer()
        strategy = _Strategy(result=_ok(_response(steps=3, tokens=42)))
        ex = _self(_tracer=tracer, _llm=SimpleNamespace(model="m", provider="p"))
        result = await run_support.execute_strategy(
            ex,
            strategy,
            AGENT,
            "do it",
            "s-1",
            [],
            [],
            None,
            {"tool_registry": "registry-1"},
        )
        assert result.is_ok()
        assert tracer.calls == [("test-agent", "do it", "s-1")]
        assert tracer.span.attributes == {
            "agent.steps": 3,
            "agent.tokens": 42,
            "agent.tool_calls": 0,
        }

    async def test_ok_result_without_span_still_ok(self):
        strategy = _Strategy(result=_ok(_response()))
        ex = _self(_tracer=_Tracer(with_span=False))
        result = await run_support.execute_strategy(
            ex, strategy, AGENT, "do it", None, [], [], None, {}
        )
        assert result.is_ok()

    def _check_strategy_call_shape(self, strategy: _Strategy) -> None:
        kwargs = strategy.kwargs
        assert kwargs["message"] == "do it"
        assert kwargs["llm"].model == "gpt-5"
        assert kwargs["system_prompt"] == "You are helpful."
        assert kwargs["temperature"] == 0.3
        assert kwargs["tool_registry"] == "registry-1"
        assert kwargs["guard_pipeline"] is None
        assert kwargs["memory"] is None
        assert kwargs["history"] == [{"role": "user", "content": "prior"}]
        assert kwargs["extra"] == "passed-through"

    async def test_strategy_receives_normalized_kwargs(self):
        strategy = _Strategy(result=_ok(_response()))
        history = [ChatMessage(role=Role.USER, content="prior")]
        ex = _self()
        await run_support.execute_strategy(
            ex,
            strategy,
            AGENT,
            "do it",
            "s-1",
            history,
            [],
            None,
            {"tool_registry": "registry-1", "extra": "passed-through"},
        )
        self._check_strategy_call_shape(strategy)

    async def test_agent_error_returned_unwrapped(self):
        boom = AgentError("policy violation")
        strategy = _Strategy(result=_err(boom))
        ex = _self()
        result = await run_support.execute_strategy(
            ex, strategy, AGENT, "do it", None, [], [], None, {}
        )
        assert result.is_err()
        error = result.unwrap_err()
        assert error is not boom
        assert error.message == "Agent strategy failed"
        assert error.details == {"error_type": "AgentError"}
        assert error.cause is None
        assert "policy violation" not in error.message
        assert ex._metrics.errors == [("test-agent", "AgentError")]
        assert ex._events[0][0] == "AgentExecutionFailed"
        assert ex._events[0][1] == {
            "agent_name": "test-agent",
            "error": "Agent strategy failed",
            "error_type": "AgentError",
        }

    async def test_foreign_error_wrapped_in_agent_error(self):
        strategy = _Strategy(result=_err(ValueError("kaput")))
        ex = _self()
        result = await run_support.execute_strategy(
            ex, strategy, AGENT, "do it", None, [], [], None, {}
        )
        error = result.unwrap_err()
        assert isinstance(error, AgentError)
        assert not isinstance(error, ValueError)
        assert error.message == "Agent strategy failed"
        assert error.details == {"error_type": "ValueError"}
        assert error.cause is None
        assert "kaput" not in error.message
        assert ex._metrics.errors == [("test-agent", "ValueError")]

    async def test_observation_blocked_error_mapped(self):
        exc = ToolObservationBlockedError("blocked observation")
        strategy = _Strategy(exc=exc)
        ex = _self()
        result = await run_support.execute_strategy(
            ex, strategy, AGENT, "do it", None, [], [], None, {}
        )
        error = result.unwrap_err()
        assert error.message == "Tool observation blocked by guards"
        assert error.details == {"error_type": "ToolObservationBlockedError"}
        assert error.cause is None
        assert "blocked observation" not in error.message
        assert ex._metrics.errors == [
            ("test-agent", "ToolObservationBlockedError")
        ]

    async def test_observation_guard_error_mapped(self):
        exc = ToolObservationGuardError("private-observation-guard-tenant-42")
        strategy = _Strategy(exc=exc)
        ex = _self()
        result = await run_support.execute_strategy(
            ex, strategy, AGENT, "do it", None, [], [], None, {}
        )
        error = result.unwrap_err()
        assert error.message == "Tool observation guard evaluation failed"
        assert error.details == {"error_type": "ToolObservationGuardError"}
        assert error.cause is None
        assert "private-observation-guard-tenant-42" not in error.message

    async def test_generic_exception_wrapped(self):
        strategy = _Strategy(exc=RuntimeError("strategy-down"))
        ex = _self()
        result = await run_support.execute_strategy(
            ex, strategy, AGENT, "do it", None, [], [], None, {}
        )
        error = result.unwrap_err()
        assert error.message == "Agent strategy failed"
        assert error.details == {"error_type": "RuntimeError"}
        assert error.cause is None
        assert "strategy-down" not in error.message
        assert ex._metrics.errors == [("test-agent", "RuntimeError")]
        assert ex._events[0][1] == {
            "agent_name": "test-agent",
            "error": "Agent strategy failed",
            "error_type": "RuntimeError",
        }


# ---------------------------------------------------------------------------
# check_output_guard
# ---------------------------------------------------------------------------


class TestCheckOutputGuard:
    def _response(self) -> AgentResponse:
        return _response(message="draft")

    async def test_no_pipeline_passthrough(self):
        ex = _self()
        response = self._response()
        assert await run_support.check_output_guard(
            ex, AGENT, None, response, "in", "s-1", "u-1"
        ) == (None, response)

    async def test_pass_replaces_message_with_final_content(self):
        pipeline = _GuardPipeline()
        pipeline.set_output(_ok(_agg(final_content="redacted")))
        ex = _self()
        err, response = await run_support.check_output_guard(
            ex, AGENT, pipeline, self._response(), "in", "s-1", "u-1"
        )
        assert err is None
        assert response.message == "redacted"
        assert pipeline.output_calls == [
            {"content": "draft", "original_input": "in"}
        ]

    async def test_blocked_with_reason(self):
        pipeline = _GuardPipeline()
        pipeline.set_output(_ok(_agg(blocked=True, reason="leak")))
        ex = _self()
        err, response = await run_support.check_output_guard(
            ex, AGENT, pipeline, self._response(), "in", None, None
        )
        error = err.unwrap_err()
        assert error.message == "Output blocked by security guards"
        assert "leak" not in error.message
        assert response.message == "draft"

    async def test_blocked_without_reason_uses_default(self):
        pipeline = _GuardPipeline()
        pipeline.set_output(_ok(_agg(blocked=True)))
        ex = _self()
        err, _ = await run_support.check_output_guard(
            ex, AGENT, pipeline, self._response(), "in", None, None
        )
        assert err.unwrap_err().message == "Output blocked by security guards"

    async def test_pipeline_error_short_circuits(self):
        pipeline = _GuardPipeline()
        pipeline.set_output(_err("out-boom"))
        ex = _self()
        err, response = await run_support.check_output_guard(
            ex, AGENT, pipeline, self._response(), "in", None, None
        )
        error = err.unwrap_err()
        assert error.message == "Output safety checks are temporarily unavailable."
        assert error.details == {"error_type": "str"}
        assert "out-boom" not in error.message
        assert response.message == "draft"

    async def test_evaluation_exception_wrapped(self):
        pipeline = _GuardPipeline()
        pipeline.set_output(_ok(_agg()))
        pipeline.raise_on.add("output")
        ex = _self()
        err, response = await run_support.check_output_guard(
            ex, AGENT, pipeline, self._response(), "in", None, None
        )
        error = err.unwrap_err()
        assert error.message == "Output safety checks are temporarily unavailable."
        assert error.details == {"error_type": "RuntimeError"}
        assert error.cause is None
        assert response.message == "draft"


# ---------------------------------------------------------------------------
# persist_conversation
# ---------------------------------------------------------------------------


class TestPersistConversation:
    async def test_working_memory_entries(self):
        memory = _WorkingMemory()
        ex = _self(_working_memory=memory)
        response = _response(message="answer", steps=2, tokens=10)
        await run_support.persist_conversation(
            ex, response, "question", "s-1", "u-1"
        )
        assert len(memory.added) == 2
        user_entry, assistant_entry = memory.added
        assert user_entry.id == "s-1-user-2"
        assert user_entry.role == "user"
        assert user_entry.content == "question"
        assert user_entry.owner_id == "u-1"
        assert assistant_entry.id == "s-1-assistant-2"
        assert assistant_entry.role == "assistant"
        assert assistant_entry.content == "answer"

    async def test_working_memory_owner_fallback(self):
        memory = _WorkingMemory()
        ex = _self(_working_memory=memory)
        await run_support.persist_conversation(
            ex, _response(), "q", "s-1", None
        )
        assert memory.added[0].owner_id == "s-1"
        memory2 = _WorkingMemory()
        ex2 = _self(_working_memory=memory2)
        await run_support.persist_conversation(ex2, _response(), "q", None, None)
        assert memory2.added[0].owner_id == "anonymous"
        assert memory2.added[0].id == "no-session-user-1"

    async def test_session_turns_with_tool_calls(self):
        manager = _SessionManager()
        ex = _self(_session_manager=manager)
        response = _response(
            message="done",
            steps=1,
            tool_calls=[
                SimpleNamespace(tool_name="search", result="r-1"),
                SimpleNamespace(tool_name="calc", result="42"),
            ],
            tokens=7,
        )
        await run_support.persist_conversation(
            ex, response, "q", "s-1", "u-1"
        )
        assert len(manager.turns) == 2
        user_turn, assistant_turn = [turn for _, turn in manager.turns]
        assert user_turn.turn_id == "s-1-user-1"
        assert user_turn.role == "user"
        assert assistant_turn.turn_id == "s-1-assistant-1"
        assert assistant_turn.role == "assistant"
        assert assistant_turn.tokens_used == 7
        assert assistant_turn.tool_calls == [
            {"name": "search", "result": "r-1"},
            {"name": "calc", "result": "42"},
        ]
        assert all(sid == "s-1" for sid, _ in manager.turns)

    async def test_session_manager_error_degrades(self):
        manager = _SessionManager()

        async def _boom(session_id, turn):
            raise RuntimeError("turn-down")

        manager.add_turn = _boom  # type: ignore[method-assign]
        ex = _self(_session_manager=manager)
        await run_support.persist_conversation(
            ex, _response(), "q", "s-1", None
        )

    async def test_legacy_memory_add_shape(self):
        memory = _LegacyMemory()
        ex = _self(_memory=memory)
        await run_support.persist_conversation(
            ex, _response(message="a"), "q", "s-1", None
        )
        assert memory.add_calls == [("user", "q"), ("assistant", "a")]

    async def test_legacy_memory_add_message_shape(self):
        memory = _LegacyMemoryAddMessageOnly()
        ex = _self(_memory=memory)
        await run_support.persist_conversation(
            ex, _response(message="a"), "q", "s-1", None
        )
        assert len(memory.add_message_calls) == 2
        assert memory.add_message_calls[0].role.name == "USER"
        assert memory.add_message_calls[0].content == "q"
        assert memory.add_message_calls[1].role.name == "ASSISTANT"
        assert memory.add_message_calls[1].content == "a"

    async def test_all_sources_raise_still_degrades(self):
        memory = _WorkingMemory()
        memory.raise_on.add("add")
        manager = _SessionManager()

        async def _boom(session_id, turn):
            raise RuntimeError("turn-down")

        manager.add_turn = _boom  # type: ignore[method-assign]
        legacy = _LegacyMemory()
        legacy.raise_on.add("add")
        ex = _self(
            _working_memory=memory, _session_manager=manager, _memory=legacy
        )
        await run_support.persist_conversation(
            ex, _response(), "q", "s-1", "u-1"
        )


# ---------------------------------------------------------------------------
# track_cost / datetime_now_utc
# ---------------------------------------------------------------------------


class TestTrackCost:
    async def test_skipped_without_governance_or_estimator(self):
        ex = _self(_cost_estimator=_CostEstimator())
        response = _response(tokens=10)
        assert await run_support.track_cost(ex, response, "u-1") is response

    async def test_skipped_without_tokens(self):
        ex = _self(
            _governance=_Governance(), _cost_estimator=_CostEstimator()
        )
        response = _response(tokens=0)
        assert await run_support.track_cost(ex, response, "u-1") is response

    async def test_estimates_and_tracks(self):
        governance = _Governance()
        estimator = _CostEstimator(cost=0.42)
        ex = _self(_governance=governance, _cost_estimator=estimator)
        response = _response(tokens=12, message="done")
        tracked = await run_support.track_cost(ex, response, "u-1")
        assert tracked.total_cost == 0.42
        assert tracked.message == "done"
        assert estimator.calls == [
            {
                "model": "gpt-5",
                "total_tokens": 12,
                "provider": "openai",
                "prompt_tokens": 6,
                "completion_tokens": 6,
            }
        ]
        assert governance.cost_calls == [
            {"cost": 0.42, "model": "gpt-5", "user_id": "u-1"}
        ]

    async def test_estimator_error_degrades(self):
        governance = _Governance()
        ex = _self(
            _governance=governance, _cost_estimator=_CostEstimator(raises=True)
        )
        response = _response(tokens=10)
        tracked = await run_support.track_cost(ex, response, "u-1")
        assert tracked is response
        assert governance.cost_calls == []


class TestDatetimeNowUtc:
    def test_returns_aware_utc_datetime(self):
        value = run_support.datetime_now_utc()
        assert isinstance(value, datetime)
        assert value.utcoffset() is not None
        assert value.utcoffset() == datetime.now(UTC).utcoffset()


class TestModuleSurface:
    def test_module_exposes_all_stage_helpers(self):
        for name in (
            "check_request_governance",
            "check_input_guard",
            "resume_session",
            "assemble_history",
            "merge_skill_tools",
            "execute_strategy",
            "check_output_guard",
            "persist_conversation",
            "track_cost",
            "datetime_now_utc",
        ):
            assert hasattr(run_support, name)
