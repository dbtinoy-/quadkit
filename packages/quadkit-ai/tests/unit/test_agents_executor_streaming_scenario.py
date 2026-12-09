"""Scenario tests: agents executor streaming pipeline (``streaming.py``).

Covers :func:`astream` and its private helpers by driving the async
generator with a duck-typed executor stand-in and fake collaborators,
asserting the exact ``AgentEvent`` sequences (types, payloads, shared
``run_id``):

- success path (STARTED → MESSAGE → FINISHED with stats),
- governance denial / governance error degradation,
- input/output guard blocking, pipeline failures, evaluation errors,
- strategy ``Err`` results and raised exceptions,
- default strategy fallback (``ReActStrategy`` via monkeypatch),
- agent-level guard pipeline precedence over the DI pipeline,
- ``tool_registry`` kwarg pass-through (BUG #51 regression for the
  streaming path),
- skill schema merge and history loading.

No real LLM, network, or storage is touched.
"""

from __future__ import annotations

from types import SimpleNamespace
import uuid

from quadkit.ai.agents.executor import streaming
from quadkit.contracts.ai.agents import AgentError, AgentResponse
from quadkit.contracts.ai.llm import ChatMessage, Role


def _agent(**overrides: object):
    base = SimpleNamespace(
        name="stream-agent",
        system_prompt="You are helpful.",
        temperature=0.3,
        memory=None,
        tools=None,
        guard_pipeline=None,
        strategy=None,
    )
    for key, value in overrides.items():
        setattr(base, key, value)
    return base


class _Metrics:
    def __init__(self) -> None:
        self.denied: list[str] = []
        self.errors: list[tuple[str, str]] = []

    def record_governance_denied(self, agent: str) -> None:
        self.denied.append(agent)

    def record_error(self, agent: str, error_type: str) -> None:
        self.errors.append((agent, error_type))


class _Governance:
    def __init__(self, allowed: bool = True, raises: bool = False) -> None:
        self.allowed = allowed
        self.raises = raises
        self.checks: list[dict[str, object]] = []

    async def check_request(
        self, *, model: str, provider: str, user_id: str | None
    ) -> bool:
        if self.raises:
            raise RuntimeError("governance-down")
        self.checks.append(
            {"model": model, "provider": provider, "user_id": user_id}
        )
        return self.allowed


class _GuardPipeline:
    def __init__(self) -> None:
        self.input_results: list[object] = []
        self.output_results: list[object] = []
        self.input_calls: list[dict[str, object]] = []
        self.output_calls: list[dict[str, object]] = []
        self.raise_on: set[str] = set()
        self.tag = "pipeline"

    def set_input(self, result: object) -> None:
        self.input_results.append(result)

    def set_output(self, result: object) -> None:
        self.output_results.append(result)

    async def check_input(self, content, *, messages=None, metadata=None):
        self.input_calls.append({"content": content, "metadata": metadata})
        if "input" in self.raise_on:
            raise RuntimeError("guard-down")
        return self.input_results.pop(0)

    async def check_output(self, content, *, original_input=None, metadata=None):
        self.output_calls.append(
            {"content": content, "original_input": original_input}
        )
        if "output" in self.raise_on:
            raise RuntimeError("guard-down")
        return self.output_results.pop(0)


class _WorkingMemory:
    def __init__(self) -> None:
        self.entries: list[object] = []
        self.raise_on: set[str] = set()

    async def assemble(self, *, query, token_budget, owner_id, session_id=None):
        if "assemble" in self.raise_on:
            raise RuntimeError("memory-down")
        self.last_assemble = {
            "query": query,
            "token_budget": token_budget,
            "owner_id": owner_id,
            "session_id": session_id,
        }
        return self.entries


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
    base = SimpleNamespace(
        _governance=None,
        _llm=SimpleNamespace(model="gpt-5", provider="openai"),
        _metrics=_Metrics(),
        _session_manager=None,
        _working_memory=None,
        _memory=None,
        _skill_registry=None,
        _guard_pipeline=None,
        _event_bus=None,
    )
    for key, value in attrs.items():
        setattr(base, key, value)
    return base


def _response(message: str = "streamed") -> AgentResponse:
    return AgentResponse(
        message=message,
        steps=["s1", "s2"],
        tool_calls=[SimpleNamespace(tool_name="t", result="r")],
        total_tokens=33,
        duration_ms=12.5,
        metadata={},
    )


def _ok(value: object):
    from quadkit.result import Ok

    return Ok(value)


def _err(value: object):
    from quadkit.result import Err

    return Err(value)


def _agg(blocked: bool = False, final_content: str = ""):
    return SimpleNamespace(
        blocked=blocked,
        blocking_result=None,
        final_content=final_content,
    )


async def _collect(ex, agent, message, **kwargs) -> list:
    events = []
    async for event in streaming.astream(ex, agent, message, **kwargs):
        events.append(event)
    return events


def _types(events: list) -> list:
    return [e.type.name for e in events]


class TestAstreamSuccess:
    async def test_success_event_sequence_and_payloads(self):
        strategy = _Strategy(result=_ok(_response()))
        ex = _self()
        agent = _agent(strategy=strategy)
        events = await _collect(ex, agent, "hello", session_id="s-1", user_id="u-1")

        assert _types(events) == ["STARTED", "MESSAGE", "FINISHED"]
        run_ids = {e.run_id for e in events}
        assert len(run_ids) == 1
        uuid.UUID(run_ids.pop())  # valid uuid4 string

        started = events[0].data
        assert started == {
            "agent_name": "stream-agent",
            "session_id": "s-1",
            "user_id": "u-1",
            "message_length": len("hello"),
        }

        message = events[1].data
        assert message == {"message": "streamed", "agent_name": "stream-agent"}

        finished = events[2].data
        assert finished["success"] is True
        assert finished["message"] == "streamed"
        assert finished["steps"] == 2
        assert finished["tool_calls"] == 1
        assert finished["total_tokens"] == 33
        assert finished["duration_ms"] == 12.5

    async def test_strategy_receives_normalized_kwargs(self):
        strategy = _Strategy(result=_ok(_response()))
        ex = _self()
        agent = _agent(strategy=strategy, tools=["tool-a"])
        await _collect(
            ex,
            agent,
            "hello",
            tool_registry="registry-1",
            extra="passed-through",
        )
        kwargs = strategy.kwargs
        assert kwargs["message"] == "hello"
        assert kwargs["llm"].model == "gpt-5"
        assert kwargs["system_prompt"] == "You are helpful."
        assert kwargs["temperature"] == 0.3
        assert kwargs["tools"] == ["tool-a"]
        assert kwargs["tool_registry"] == "registry-1"
        assert kwargs["extra"] == "passed-through"
        assert kwargs["history"] == []

    async def test_tool_registry_kwarg_does_not_collide(self):
        # BUG #51 regression: run(**kwargs) documents tool_registry as a
        # pass-through; the explicit kwarg must not double-pass it.
        strategy = _Strategy(result=_ok(_response()))
        ex = _self()
        agent = _agent(strategy=strategy)
        events = await _collect(ex, agent, "hello", tool_registry="reg")
        assert _types(events) == ["STARTED", "MESSAGE", "FINISHED"]
        assert strategy.kwargs["tool_registry"] == "reg"

    async def test_none_tools_become_empty_list(self):
        strategy = _Strategy(result=_ok(_response()))
        ex = _self()
        agent = _agent(strategy=strategy, tools=None)
        await _collect(ex, agent, "hello")
        assert strategy.kwargs["tools"] == []

    async def test_skill_schemas_merged_into_tools(self):
        strategy = _Strategy(result=_ok(_response()))
        ex = _self(_skill_registry=_SkillRegistry([{"name": "skill"}]))
        agent = _agent(strategy=strategy, tools=["tool-a"])
        await _collect(ex, agent, "hello")
        assert strategy.kwargs["tools"] == ["tool-a", {"name": "skill"}]

    async def test_history_loaded_from_working_memory(self):
        memory = _WorkingMemory()
        memory.entries = [SimpleNamespace(role="user", content="prior")]
        strategy = _Strategy(result=_ok(_response()))
        ex = _self(_working_memory=memory)
        agent = _agent(strategy=strategy)
        await _collect(ex, agent, "hello", session_id="s-1")
        assert strategy.kwargs["history"] == [
            {"role": "user", "content": "prior"}
        ]
        assert memory.last_assemble["owner_id"] == "s-1"
        assert memory.last_assemble["token_budget"] == 4096

    async def test_agent_guard_pipeline_wins_over_di(self):
        agent_pipeline = _GuardPipeline()
        agent_pipeline.set_input(_ok(_agg()))
        agent_pipeline.set_output(_ok(_agg()))
        di_pipeline = _GuardPipeline()
        strategy = _Strategy(result=_ok(_response()))
        ex = _self(_guard_pipeline=di_pipeline)
        agent = _agent(strategy=strategy, guard_pipeline=agent_pipeline)
        events = await _collect(ex, agent, "hello")
        assert _types(events) == ["STARTED", "MESSAGE", "FINISHED"]
        assert len(agent_pipeline.input_calls) == 1
        assert len(agent_pipeline.output_calls) == 1
        assert di_pipeline.input_calls == []
        assert di_pipeline.output_calls == []

    async def test_di_guard_pipeline_used_when_agent_has_none(self):
        di_pipeline = _GuardPipeline()
        di_pipeline.set_input(_ok(_agg()))
        di_pipeline.set_output(_ok(_agg()))
        strategy = _Strategy(result=_ok(_response()))
        ex = _self(_guard_pipeline=di_pipeline)
        agent = _agent(strategy=strategy)
        events = await _collect(ex, agent, "hello")
        assert _types(events) == ["STARTED", "MESSAGE", "FINISHED"]
        assert len(di_pipeline.input_calls) == 1

    async def test_default_strategy_fallback(self, monkeypatch):
        fallbacks: list[str] = []

        class _FakeReAct:
            def __init__(self) -> None:
                fallbacks.append("constructed")
                self._inner = _Strategy(result=_ok(_response()))

            async def execute(self, **kwargs):
                return await self._inner.execute(**kwargs)

        monkeypatch.setattr(
            "quadkit.ai.agents.strategies.react.ReActStrategy", _FakeReAct
        )
        ex = _self()
        agent = _agent(strategy=None)
        events = await _collect(ex, agent, "hello")
        assert fallbacks == ["constructed"]
        assert _types(events) == ["STARTED", "MESSAGE", "FINISHED"]


class TestAstreamFailures:
    async def test_governance_denied_sequence(self):
        ex = _self(_governance=_Governance(allowed=False))
        events = await _collect(ex, _agent(), "hello", user_id="u-1")
        assert _types(events) == ["STARTED", "ERROR", "FINISHED"]
        assert events[1].data == {
            "error": "Governance denied request",
            "agent_name": "stream-agent",
        }
        assert events[2].data == {
            "agent_name": "stream-agent",
            "success": False,
            "error": "Governance denied",
        }

    async def test_governance_error_degrades_to_allowed(self):
        ex = _self(_governance=_Governance(raises=True))
        strategy = _Strategy(result=_ok(_response()))
        events = await _collect(ex, _agent(strategy=strategy), "hello")
        assert _types(events) == ["STARTED", "MESSAGE", "FINISHED"]

    async def test_input_blocked_sequence(self):
        pipeline = _GuardPipeline()
        pipeline.set_input(_ok(_agg(blocked=True)))
        ex = _self(_guard_pipeline=pipeline)
        events = await _collect(ex, _agent(), "hello")
        assert _types(events) == ["STARTED", "ERROR", "FINISHED"]
        assert events[1].data["error"] == "Input blocked by guard pipeline"
        assert events[2].data["error"] == "Input blocked"
        assert events[2].data["success"] is False

    async def test_input_guard_failure_sequence(self):
        pipeline = _GuardPipeline()
        pipeline.set_input(_err("guard-down"))
        ex = _self(_guard_pipeline=pipeline)
        events = await _collect(ex, _agent(), "hello")
        assert _types(events) == ["STARTED", "ERROR", "FINISHED"]
        assert events[1].data["error"] == "Input blocked by guard pipeline"

    async def test_input_guard_exception_blocks(self):
        pipeline = _GuardPipeline()
        pipeline.raise_on.add("input")
        ex = _self(_guard_pipeline=pipeline)
        events = await _collect(ex, _agent(), "hello")
        assert _types(events) == ["STARTED", "ERROR", "FINISHED"]

    async def test_strategy_error_result_sequence(self):
        boom = AgentError("policy violation")
        strategy = _Strategy(result=_err(boom))
        ex = _self()
        events = await _collect(ex, _agent(strategy=strategy), "hello")
        assert _types(events) == ["STARTED", "ERROR", "FINISHED"]
        assert events[1].data["error"] == "Agent strategy failed"
        assert events[1].data["error_type"] == "AgentError"
        assert events[2].data["success"] is False
        assert events[2].data["error"] == "Agent strategy failed"
        assert events[2].data["error_type"] == "AgentError"
        assert "policy violation" not in repr([event.data for event in events])

    async def test_strategy_exception_sequence(self):
        strategy = _Strategy(exc=RuntimeError("strategy-down"))
        ex = _self()
        events = await _collect(ex, _agent(strategy=strategy), "hello")
        assert _types(events) == ["STARTED", "ERROR", "FINISHED"]
        assert events[1].data["error"] == "Agent execution failed"
        assert events[1].data["error_type"] == "RuntimeError"
        assert events[2].data["success"] is False
        assert events[2].data["error"] == "Agent execution failed"
        assert events[2].data["error_type"] == "RuntimeError"
        assert "strategy-down" not in repr([event.data for event in events])

    async def test_output_blocked_sequence(self):
        pipeline = _GuardPipeline()
        pipeline.set_input(_ok(_agg(final_content="hello")))
        pipeline.set_output(_ok(_agg(blocked=True)))
        strategy = _Strategy(result=_ok(_response()))
        ex = _self(_guard_pipeline=pipeline)
        events = await _collect(ex, _agent(strategy=strategy), "hello")
        assert _types(events) == ["STARTED", "ERROR", "FINISHED"]
        assert events[1].data["error"] == "Output blocked by guard pipeline"
        assert events[2].data["error"] == "Output blocked"
        assert pipeline.output_calls == [
            {"content": "streamed", "original_input": "hello"}
        ]

    async def test_output_guard_exception_blocks(self):
        pipeline = _GuardPipeline()
        pipeline.set_input(_ok(_agg()))
        pipeline.set_output(_ok(_agg()))
        pipeline.raise_on.add("output")
        strategy = _Strategy(result=_ok(_response()))
        ex = _self(_guard_pipeline=pipeline)
        events = await _collect(ex, _agent(strategy=strategy), "hello")
        assert _types(events) == ["STARTED", "ERROR", "FINISHED"]


class TestPrivateHelpers:
    async def test_check_governance_matrix(self):
        assert await streaming._check_governance(_self(), _agent(), "u") is True
        assert (
            await streaming._check_governance(
                _self(_governance=_Governance(True)), _agent(), "u"
            )
            is True
        )
        assert (
            await streaming._check_governance(
                _self(_governance=_Governance(False)), _agent(), "u"
            )
            is False
        )
        assert (
            await streaming._check_governance(
                _self(_governance=_Governance(raises=True)), _agent(), "u"
            )
            is True
        )

    async def test_check_guard_input_matrix(self):
        pipeline = _GuardPipeline()
        pipeline.set_input(_ok(_agg(final_content="sanitized")))
        assert await streaming._check_guard_input(
            _self(), pipeline, "m", "s", "u"
        ) == (True, "sanitized")
        assert await streaming._check_guard_input(
            _self(), None, "m", None, None
        ) == (True, "m")

        pipeline2 = _GuardPipeline()
        pipeline2.set_input(_ok(_agg(blocked=True)))
        assert await streaming._check_guard_input(
            _self(), pipeline2, "m", "s", None
        ) == (False, "m")

        pipeline3 = _GuardPipeline()
        pipeline3.set_input(_err("private-guard-error"))
        assert await streaming._check_guard_input(
            _self(), pipeline3, "m", "s", None
        ) == (False, "m")

        pipeline4 = _GuardPipeline()
        pipeline4.raise_on.add("input")
        assert await streaming._check_guard_input(
            _self(), pipeline4, "m", "s", None
        ) == (False, "m")

    async def test_check_guard_output_matrix(self):
        pipeline = _GuardPipeline()
        pipeline.set_output(_ok(_agg(final_content="safe-output")))
        assert await streaming._check_guard_output(
            _self(), pipeline, "out", "in", "s", "u"
        ) == (True, "safe-output")
        assert await streaming._check_guard_output(
            _self(), None, "out", "in", None, None
        ) == (True, "out")

        pipeline2 = _GuardPipeline()
        pipeline2.set_output(_ok(_agg(blocked=True)))
        assert await streaming._check_guard_output(
            _self(), pipeline2, "out", "in", "s", None
        ) == (False, "out")

        pipeline3 = _GuardPipeline()
        pipeline3.set_output(_err("private-guard-error"))
        assert await streaming._check_guard_output(
            _self(), pipeline3, "out", "in", "s", None
        ) == (False, "out")

        pipeline4 = _GuardPipeline()
        pipeline4.raise_on.add("output")
        assert await streaming._check_guard_output(
            _self(), pipeline4, "out", "in", "s", None
        ) == (False, "out")

    async def test_load_history_from_working_memory(self):
        memory = _WorkingMemory()
        memory.entries = [SimpleNamespace(role="assistant", content="old")]
        history = await streaming._load_history(
            _self(_working_memory=memory), "q", "s-1"
        )
        assert [m.content for m in history] == ["old"]
        assert history[0].role is Role.ASSISTANT
        assert isinstance(history[0], ChatMessage)

    async def test_load_history_working_memory_error_degrades(self):
        memory = _WorkingMemory()
        memory.raise_on.add("assemble")
        assert (
            await streaming._load_history(_self(_working_memory=memory), "q", "s")
            == []
        )

    async def test_load_history_owner_fallback(self):
        memory = _WorkingMemory()
        memory.entries = []
        await streaming._load_history(_self(_working_memory=memory), "q", None)
        assert memory.last_assemble["owner_id"] == "anonymous"

    async def test_merge_skills_matrix(self):
        tools: list = []
        await streaming._merge_skills(_self(), tools)
        assert tools == []

        tools = ["base"]
        await streaming._merge_skills(
            _self(_skill_registry=_SkillRegistry([{"name": "s"}])), tools
        )
        assert tools == ["base", {"name": "s"}]

        tools = []
        await streaming._merge_skills(
            _self(_skill_registry=_SkillRegistry(raises=True)), tools
        )
        assert tools == []
