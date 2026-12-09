"""Cross-package scenario: agent execution over a real LLM client.

Drives the real agents executor (``AgentExecutorImpl`` +
``FunctionCallingStrategy``) with the real llm ``GeminiClient`` pointed
at an in-process aiohttp server that speaks the Gemini REST wire
protocol (``/v1beta/models/{model}:generateContent``).  The scripted
upstream answers the first turn with a ``functionCall`` part and the
second turn (after the tool result) with the final text, exercising:

* llm: real request serialization (contents/systemInstruction/tools),
  HTTP transport, response parsing (functionCall → ToolCall, usage),
* agents: executor lifecycle (governance/guard/session/metrics/events),
  the native function-calling loop, real tool execution,
* contracts: ``Completion``/``ToolCall``/``AgentResponse``/``Result``.

A second test exercises the error path: a 500 from the upstream
surfaces as ``Err(LLMError)`` from ``client.complete``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from aiohttp import web
import pytest

from quadkit.ai.agents import AgentBase, AgentExecutorImpl
from quadkit.ai.agents.strategies.function_calling import FunctionCallingStrategy
from quadkit.ai.agents.tools import tool
from quadkit.ai.llm.clients.gemini import GeminiClient
from quadkit.ai.llm.config import ClientConfig
from quadkit.ai.llm.exceptions import LLMModelNotFoundError
from quadkit.ai.llm.types import ChatMessage

FINAL_ANSWER = "Sunny in Tokyo, 21C."
TOOL_RESULT = "Sunny, 21C"


# --------------------------------------------------------------------------
# fake Gemini upstream
# --------------------------------------------------------------------------


@dataclass
class FakeGemini:
    """Scripted Gemini REST endpoint recorder."""

    port: int
    calls: list[dict[str, Any]] = field(default_factory=list)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


def _make_fake_gemini_app() -> tuple[web.Application, FakeGemini]:
    fake = FakeGemini(port=0)

    async def generate_content(request: web.Request) -> web.Response:
        body = await request.json()
        fake.calls.append(body)
        model = request.match_info["model"]
        if model == "missing-model":
            return web.json_response(
                {"error": {"code": 404, "message": "model not found"}}, status=404
            )

        contents = body.get("contents", [])
        has_tool_result = any(
            "functionResponse" in part
            for turn in contents
            for part in turn.get("parts", [])
        )
        if has_tool_result:
            parts = [{"text": FINAL_ANSWER}]
        else:
            parts = [{"functionCall": {"name": "get_weather", "args": {"city": "Tokyo"}}}]
        return web.json_response(
            {
                "candidates": [
                    {"content": {"role": "model", "parts": parts}, "finishReason": "STOP"}
                ],
                "usageMetadata": {
                    "promptTokenCount": 12,
                    "candidatesTokenCount": 7,
                    "totalTokenCount": 19,
                },
            }
        )

    app = web.Application()
    app.router.add_post("/v1beta/models/{model}:generateContent", generate_content)
    return app, fake


@pytest.fixture
async def fake_gemini():
    app, fake = _make_fake_gemini_app()
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    fake.port = site._server.sockets[0].getsockname()[1]  # noqa: SLF001
    yield fake
    await runner.cleanup()


# --------------------------------------------------------------------------
# agent under test
# --------------------------------------------------------------------------


@tool
async def get_weather(city: str) -> str:
    """Return the current weather for a city."""
    return f"{TOOL_RESULT} ({city})"


class WeatherAgent(AgentBase):
    """A weather agent that must call its tool before answering."""

    name = "weather_agent"
    system_prompt = "You answer weather questions using the get_weather tool."
    strategy = FunctionCallingStrategy()

    @property
    def tools(self) -> list[Any]:
        return [get_weather]


def _client(fake: FakeGemini) -> GeminiClient:
    return GeminiClient(
        ClientConfig(
            provider="gemini",
            model="gemini-fake",
            api_key="test-key",
            api_base=fake.base_url,
            timeout=15.0,
        )
    )


# --------------------------------------------------------------------------
# scenarios
# --------------------------------------------------------------------------


@pytest.mark.scenario
async def test_agent_runs_tool_loop_over_real_llm_client(fake_gemini: FakeGemini) -> None:
    """Full agent run: tool call, real tool execution, final answer."""
    client = _client(fake_gemini)
    executor = AgentExecutorImpl(llm=client)
    result = await executor.run(WeatherAgent(), "What's the weather in Tokyo?")

    assert result.is_ok(), str(result.unwrap_err())
    response = result.unwrap()

    # the scripted final answer came through the real client parsing
    assert FINAL_ANSWER in response.message
    # the tool was actually executed with the LLM-provided argument
    assert len(response.tool_calls) == 1
    record = response.tool_calls[0]
    assert record.tool_name == "get_weather"
    assert record.arguments == {"city": "Tokyo"}
    assert TOOL_RESULT in str(record.result)
    # usage flowed from the upstream usageMetadata through Completion
    assert response.total_tokens >= 19

    # the wire exchange: two upstream calls
    assert len(fake_gemini.calls) == 2
    first, second = fake_gemini.calls
    # first call advertised the tool schema to the model
    declarations = first.get("tools", [{}])[0].get("functionDeclarations", [])
    assert any(d.get("name") == "get_weather" for d in declarations), first
    # second call carried the tool result as a functionResponse part
    assert any(
        "functionResponse" in part
        for turn in second.get("contents", [])
        for part in turn.get("parts", [])
    ), second
    await client.close()


@pytest.mark.scenario
async def test_agent_tool_result_visible_in_conversation(fake_gemini: FakeGemini) -> None:
    """The executed tool output is what the model sees on the next turn."""
    client = _client(fake_gemini)
    executor = AgentExecutorImpl(llm=client)
    result = await executor.run(WeatherAgent(), "What's the weather in Tokyo?")
    assert result.is_ok()

    second = fake_gemini.calls[-1]
    response_parts = [
        part
        for turn in second.get("contents", [])
        for part in turn.get("parts", [])
        if "functionResponse" in part
    ]
    (function_response,) = response_parts
    assert function_response["functionResponse"]["name"] == "get_weather"
    assert TOOL_RESULT in str(function_response["functionResponse"]["response"])
    await client.close()


@pytest.mark.scenario
async def test_upstream_404_surfaces_as_model_not_found(fake_gemini: FakeGemini) -> None:
    """A 404 from the upstream is an Err(LLMModelNotFoundError)."""
    client = GeminiClient(
        ClientConfig(
            provider="gemini",
            model="missing-model",
            api_key="test-key",
            api_base=fake_gemini.base_url,
            timeout=15.0,
        )
    )
    result = await client.complete([ChatMessage(role="user", content="hello")])
    await client.close()

    assert result.is_err()
    assert isinstance(result.unwrap_err(), LLMModelNotFoundError)


@pytest.mark.scenario
async def test_agent_without_llm_is_config_error(fake_gemini: FakeGemini) -> None:
    """An executor with no LLM client fails fast with a stable error."""
    executor = AgentExecutorImpl()
    result = await executor.run(WeatherAgent(), "What's the weather in Tokyo?")
    assert result.is_err()
    del fake_gemini
