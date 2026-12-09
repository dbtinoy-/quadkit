"""Cross-package scenario: llm streaming and structured extraction.

Extends the fake Gemini upstream with the two remaining llm entry
points and drives them through the real client:

* ``stream_chat`` — SSE ``streamGenerateContent`` body parsed into
  ``StreamChunk`` deltas (text + thinking), collected via the contracts
  ``AsyncStream`` typed error channel,
* ``StructuredExtractor`` — a real ``complete`` round trip whose text
  answer is markdown-fenced JSON, parsed and validated into a pydantic
  model,
* ``JSONExtractor``/``extract_json_block``/``StructuredOutputParser`` —
  the robust JSON recovery strategies (fences, prose, arrays) and the
  parser's typed failures.
"""

from __future__ import annotations

from typing import Any

from aiohttp import web
from pydantic import BaseModel
import pytest

from quadkit.ai.llm.clients.gemini import GeminiClient
from quadkit.ai.llm.config import ClientConfig
from quadkit.ai.llm.conversation.manager import ConversationManager
from quadkit.ai.llm.exceptions import LLMContentFilterError
from quadkit.ai.llm.structured import StructuredExtractor, extract_json_block
from quadkit.ai.llm.structured.exceptions import (
    ParseError,
    SchemaValidationError,
)
from quadkit.ai.llm.structured.extractor import JSONExtractor
from quadkit.ai.llm.structured.parser import StructuredOutputParser
from quadkit.ai.llm.types import ChatMessage, Role

STREAM_TEXT = "Streamed hello."
EXTRACTED_JSON = (
    "Here are the order facts:\n"
    "```json\n"
    '{"order_id": "ORD-42", "total": 42.5, "items": ["tea", "bread"]}\n'
    "```"
)


class OrderFacts(BaseModel):
    """Structured output shape for the extraction scenario."""

    order_id: str
    total: float
    items: list[str]


def _sse_body() -> str:
    """A Gemini SSE body: thinking part, text deltas, final usage chunk."""
    lines = [
        "data: "
        + _sse_chunk(
            parts=[{"text": "thinking...", "thought": True}],
        ),
        "data: " + _sse_chunk(parts=[{"text": "Streamed "}]),
        "data: " + _sse_chunk(parts=[{"text": "hello."}]),
        "data: "
        + _sse_chunk(
            parts=[{"text": ""}],
            usage={"promptTokenCount": 4, "candidatesTokenCount": 3, "totalTokenCount": 7},
        ),
    ]
    return "\n\n".join(lines) + "\n\n"


def _sse_chunk(
    parts: list[dict[str, Any]], usage: dict[str, int] | None = None
) -> str:
    from quadkit.serialization import dumps_str

    chunk: dict[str, Any] = {
        "candidates": [{"content": {"role": "model", "parts": parts}}]
    }
    if usage is not None:
        chunk["usageMetadata"] = usage
    return dumps_str(chunk)


@pytest.fixture
async def fake_gemini():
    calls: list[dict[str, Any]] = []

    async def generate_content(request: web.Request) -> web.Response:
        body = await request.json()
        calls.append(body)
        model = request.match_info["model"]
        if model == "gemini-extract":
            return web.json_response(
                {
                    "candidates": [
                        {
                            "content": {"role": "model", "parts": [{"text": EXTRACTED_JSON}]},
                            "finishReason": "STOP",
                        }
                    ],
                    "usageMetadata": {
                        "promptTokenCount": 20,
                        "candidatesTokenCount": 10,
                        "totalTokenCount": 30,
                    },
                }
            )
        return web.json_response({"candidates": []})

    async def stream_generate_content(request: web.Request) -> web.Response:
        body = await request.json()
        calls.append(body)
        return web.Response(text=_sse_body(), content_type="text/plain")

    app = web.Application()
    app.router.add_post("/v1beta/models/{model}:generateContent", generate_content)
    app.router.add_post(
        "/v1beta/models/{model}:streamGenerateContent", stream_generate_content
    )

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # noqa: SLF001
    yield {"port": port, "calls": calls}
    await runner.cleanup()


def _client(port: int, model: str = "gemini-fake") -> GeminiClient:
    return GeminiClient(
        ClientConfig(
            provider="gemini",
            model=model,
            api_key="test-key",
            api_base=f"http://127.0.0.1:{port}",
            timeout=15.0,
        )
    )


# --------------------------------------------------------------------------
# streaming
# --------------------------------------------------------------------------


@pytest.mark.scenario
async def test_stream_chat_collects_deltas(fake_gemini: dict[str, Any]) -> None:
    """SSE body becomes typed StreamChunk deltas through AsyncStream."""
    client = _client(fake_gemini["port"])
    stream = client.stream_chat([ChatMessage(role="user", content="Say hello")])
    result = await stream.collect()

    assert result.is_ok(), str(result.unwrap_err())
    chunks = result.unwrap()
    assert len(chunks) >= 3

    text = "".join(chunk.delta or "" for chunk in chunks)
    thinking = "".join(chunk.thinking_delta or "" for chunk in chunks)
    assert text == STREAM_TEXT
    assert thinking == "thinking..."
    assert any(chunk.is_thinking for chunk in chunks)
    assert all(chunk.model == "gemini-fake" for chunk in chunks)


# --------------------------------------------------------------------------
# structured extraction
# --------------------------------------------------------------------------


@pytest.mark.scenario
async def test_structured_extraction_round_trip(fake_gemini: dict[str, Any]) -> None:
    """Fenced JSON from the upstream validates into the pydantic model."""
    client = _client(fake_gemini["port"], model="gemini-extract")
    extractor = StructuredExtractor(client, default_model="gemini-extract")
    result = await extractor.extract(
        prompt="Extract the order facts.",
        output_model=OrderFacts,
        max_retries=0,
    )

    assert result.is_ok(), str(result.unwrap_err())
    facts = result.unwrap()
    assert facts.order_id == "ORD-42"
    assert facts.total == 42.5
    assert facts.items == ["tea", "bread"]

    # the extraction prompt carried the JSON schema for the output model
    sent = fake_gemini["calls"][-1]
    system_text = str(sent.get("systemInstruction", ""))
    assert "order_id" in system_text or any(
        "order_id" in str(part)
        for turn in sent.get("contents", [])
        for part in turn.get("parts", [])
    )


# --------------------------------------------------------------------------
# JSON recovery strategies
# --------------------------------------------------------------------------


@pytest.mark.scenario
def test_json_extractor_recovery_strategies() -> None:
    """Fences, prose, and embedded arrays are all recovered."""
    # markdown fence
    fenced = 'Sure!\n```json\n{"a": 1}\n```'
    assert JSONExtractor.extract(fenced) == {"a": 1}
    # raw JSON
    assert JSONExtractor.extract('{"a": 1}') == {"a": 1}
    # prose around a JSON object
    embedded = 'The result is {"a": 1} as requested.'
    assert JSONExtractor.extract(embedded) == {"a": 1}
    # array extraction
    assert JSONExtractor.extract_array('[{"a": 1}, {"a": 2}]') == [
        {"a": 1},
        {"a": 2},
    ]
    # think-preamble stripping (models that reason before answering)
    preamble = 'Let me think...\n```json\n{"a": 3}\n```'
    assert extract_json_block(preamble) == {"a": 3}


@pytest.mark.scenario
def test_structured_output_parser_typed_failures() -> None:
    """Parse and schema failures surface as typed parser errors."""
    parser = StructuredOutputParser(OrderFacts)

    good = parser.parse('{"order_id": "ORD-1", "total": 1.0, "items": []}')
    assert good.order_id == "ORD-1"

    with pytest.raises(ParseError):
        parser.parse("no json here at all")

    with pytest.raises(SchemaValidationError):
        parser.parse('{"order_id": "ORD-1"}')  # missing required fields


@pytest.mark.scenario
async def test_conversation_manager_history_over_real_client(
    fake_gemini: dict[str, Any],
) -> None:
    """ConversationManager drives the client and trims long histories."""
    client = _client(fake_gemini["port"])

    # plain generateContent with no matching script returns an empty
    # candidate list; the manager must surface a usable completion path
    manager = ConversationManager(
        client,
        system_prompt="You are terse.",
        max_tokens=100,
        reserve_tokens=50,
    )
    await manager.add_message(Role.USER, "hello")
    history = manager.get_history()
    assert len(history) >= 2  # system + user
    assert any(
        message.role == Role.USER and "hello" in str(message.content)
        for message in history
    )

    # fill the window past the trim threshold, then run one chat turn —
    # chat() re-counts tokens and trims before calling the upstream
    for i in range(20):
        await manager.add_message(Role.USER, f"message number {i} " + "x" * 30)
    assert len(manager.get_history()) == 22

    # the fake upstream returns no candidates for this model, so the
    # turn raises a content-filter error — but trimming already ran
    # before the upstream call
    with pytest.raises(LLMContentFilterError):
        await manager.chat("trim me")
    trimmed = manager.get_history()
    assert trimmed[0].role == Role.SYSTEM
    assert len(trimmed) < 22
    await client.close()
