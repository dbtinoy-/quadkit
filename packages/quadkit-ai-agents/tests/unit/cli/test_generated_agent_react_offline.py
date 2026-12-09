"""A0 exit gates 1 and 2: generated modules import and the loop runs offline.

Gate 1: the CLI's ``agent`` and ``agent-tool`` generators emit modules
into a scratch project and both import.
Gate 2: a test using the scripted client runs the ReAct loop offline and
asserts a tool call, with no provider key in the environment.

The loop is driven exactly as production drives it — `ReActStrategy`
parsing the wire format, executing the generated ``@tool``, feeding the
observation back — with the deterministic FIFO client standing in for a
provider.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from types import ModuleType

import pytest

from quadkit.ai.agents.cli.generators.agent import AgentGenerator
from quadkit.ai.agents.cli.generators.agent_tool import AgentToolGenerator
from quadkit.ai.agents.strategies import ReActStrategy
from quadkit.result import Ok
from quadkit.testing.clients.ai import ScriptedLLMClient

_TOOL_CALL_TEXT = (
    "THOUGHT: the caller asked for the greeting value.\n"
    "ACTION: greet\n"
    'ACTION_INPUT: {"value": "hello"}'
)
_FINAL_TEXT = "THOUGHT: observation received.\nFINAL_ANSWER: greeted with hello"

#: Provider keys that must not be consulted (the gate's "no provider key
#: in the environment" condition — the scripted client never reads env).
_PROVIDER_KEY_VARS = (
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GOOGLE_API_KEY",
    "QK_AI_LLM__API_KEY",
)


def _load(path: Path) -> ModuleType:
    """Import a generated module from *path* (gate 1's "both import")."""
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[path.stem] = module
    spec.loader.exec_module(module)
    return module


def test_generated_modules_import(tmp_path: Path) -> None:
    """Gate 1: agent + tool modules render into a scratch project and import."""
    agent_result = AgentGenerator(output_dir=tmp_path / "agents").generate("Support")
    tool_result = AgentToolGenerator(output_dir=tmp_path / "tools").generate("greet")
    created = [
        p
        for p in (
            *agent_result.files_created,
            *tool_result.files_created,
        )
    ]
    assert len(created) == 2, created
    agent_module = _load(created[0])
    tool_module = _load(created[1])
    assert agent_module.NAME == "support"
    assert callable(agent_module.build_support_agent)
    assert callable(tool_module.build_greet_tools)


@pytest.mark.asyncio
async def test_react_loop_runs_offline_with_scripted_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Gate 2: the generated agent's ReAct loop executes a tool call offline."""
    for var in _PROVIDER_KEY_VARS:
        monkeypatch.delenv(var, raising=False)

    AgentGenerator(output_dir=tmp_path / "agents").generate("Support")
    tool_result = AgentToolGenerator(output_dir=tmp_path / "tools").generate("greet")
    agent_module = _load(tmp_path / "agents" / "support_agent.py")
    tool_module = _load(tool_result.files_created[0])

    tools = tool_module.build_greet_tools()
    agent = agent_module.build_support_agent(tools)
    assert agent.name == "support"
    assert [t.name for t in agent.tools] == ["greet"]

    llm = ScriptedLLMClient([_TOOL_CALL_TEXT, _FINAL_TEXT])
    result = await ReActStrategy(max_iterations=5).execute(
        "greet me",
        list(agent.tools),
        [],
        llm=llm,
        system_prompt=agent.system_prompt,
    )

    assert isinstance(result, Ok), result
    response = result.unwrap()
    # The tool ran exactly once, with the scripted arguments.
    assert len(response.tool_calls) == 1
    record = response.tool_calls[0]
    assert record.succeeded, record.error
    assert record.result == {"value": "hello"}
    # The final answer came from the second scripted completion.
    assert response.message == "greeted with hello"
    # Two LLM round-trips; the second carried the tool observation.
    assert llm.requests and llm.remaining == 0
    observation_turn = llm.requests[1]
    assert any("hello" in str(getattr(m, "content", "")) for m in observation_turn)
    # No provider key was present for the loop to fall back on.
    assert not any(os.environ.get(var) for var in _PROVIDER_KEY_VARS)
