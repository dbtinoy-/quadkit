"""Cross-package scenario: three-tier memory over real stores.

Drives the real quadkit-ai-memory stack end to end:

* ``EpisodicMemoryStore`` over the ``InMemoryMemoryBackend`` —
  record/recall/forget with owner scoping, metadata filters, and
  time-range filtering,
* ``SemanticMemoryStore``/``FactStore`` — fact triples with
  confidence-based eviction at the per-entity cap,
* ``WorkingMemoryManager`` — budgeted assembly of episodic turns +
  semantic facts into LLM context,
* the cross-package pin: an agent executor whose history comes from
  working memory, verified on the real wire request the Gemini client
  sends (the scripted upstream must see the prior conversation).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from aiohttp import web
import pytest

from quadkit.ai.agents import AgentBase, AgentExecutorImpl
from quadkit.ai.agents.strategies.function_calling import FunctionCallingStrategy
from quadkit.ai.agents.tools import tool
from quadkit.ai.llm.clients.gemini import GeminiClient
from quadkit.ai.llm.config import ClientConfig
from quadkit.ai.memory.backends.in_memory import InMemoryMemoryBackend
from quadkit.ai.memory.episodic.store import EpisodicMemoryStore
from quadkit.ai.memory.semantic.store import SemanticMemoryStore
from quadkit.ai.memory.working.manager import WorkingMemoryManager
from quadkit.contracts.ai.memory import MemoryEntry, MemoryQuery
from quadkit.contracts.core.health import HealthStatus

OWNER = "user-1"
OTHER_OWNER = "user-2"
FINAL_ANSWER = "Sunny in Osaka, 24C."
PREV_USER = "What's the weather in Tokyo?"
PREV_ASSISTANT = "Sunny in Tokyo, 21C."


def _entry(
    content: str,
    *,
    owner_id: str = OWNER,
    role: str = "user",
    minutes_ago: float = 0.0,
    importance: float = 0.5,
    metadata: dict[str, Any] | None = None,
) -> MemoryEntry:
    return MemoryEntry(
        id=str(uuid4()),
        owner_id=owner_id,
        content=content,
        role=role,
        timestamp=datetime.now(UTC) - timedelta(minutes=minutes_ago),
        importance=importance,
        metadata=metadata or {},
    )


# --------------------------------------------------------------------------
# episodic tier
# --------------------------------------------------------------------------


@pytest.mark.scenario
async def test_episodic_record_recall_forget_scoping() -> None:
    """Recall is owner-scoped; forget cannot cross owner boundaries."""
    backend = InMemoryMemoryBackend()
    store = EpisodicMemoryStore(backend)

    entries = [
        _entry("I prefer tea over coffee.", metadata={"type": "turn", "kind": "preference"}),
        _entry("What's the weather in Tokyo?", role="user", metadata={"type": "turn"}),
        _entry("Sunny in Tokyo, 21C.", role="assistant", minutes_ago=1, metadata={"type": "turn"}),
        _entry("Other tenant's private note.", owner_id=OTHER_OWNER, metadata={"type": "turn"}),
    ]
    for entry in entries:
        await store.record(entry)

    recalled = await store.recall(
        MemoryQuery(owner_id=OWNER, query="weather", top_k=10)
    )
    assert {result.entry.id for result in recalled} == {e.id for e in entries[:3]}

    # metadata filters narrow recall
    preference = await store.recall(
        MemoryQuery(
            owner_id=OWNER,
            query="tea",
            top_k=10,
            filters={"kind": "preference"},
        )
    )
    assert len(preference) == 1
    assert "tea" in preference[0].entry.content

    # time-range filtering (entry recorded 1 minute ago only)
    now = datetime.now(UTC)
    ranged = await store.recall(
        MemoryQuery(
            owner_id=OWNER,
            query="weather",
            top_k=10,
            time_range=(now - timedelta(minutes=10), now - timedelta(minutes=0.5)),
        )
    )
    assert {r.entry.content for r in ranged} == {"Sunny in Tokyo, 21C."}

    # cross-owner forget is a no-op; same-owner forget deletes
    await store.forget(entries[0].id, OTHER_OWNER)
    still = await store.recall(MemoryQuery(owner_id=OWNER, query="tea", top_k=10))
    assert any(r.entry.id == entries[0].id for r in still)

    await store.forget(entries[0].id, OWNER)
    after = await store.recall(MemoryQuery(owner_id=OWNER, query="tea", top_k=10))
    assert not any(r.entry.id == entries[0].id for r in after)

    health = await store.health_check()
    assert health.status is HealthStatus.HEALTHY


# --------------------------------------------------------------------------
# semantic tier
# --------------------------------------------------------------------------


@pytest.mark.scenario
async def test_semantic_fact_confidence_eviction() -> None:
    """At the per-entity cap the lowest-confidence fact is evicted."""
    semantic = SemanticMemoryStore(max_facts_per_entity=2)

    await semantic.store_fact(OWNER, "Tokyo", "known_for", "sushi", confidence=0.9)
    await semantic.store_fact(OWNER, "Tokyo", "located_in", "Japan", confidence=0.7)
    facts = await semantic.query_facts(OWNER, "Tokyo")
    assert {f["predicate"] for f in facts} == {"known_for", "located_in"}

    # third fact evicts the lowest-confidence one (located_in @ 0.7)
    await semantic.store_fact(OWNER, "Tokyo", "population", "14M", confidence=0.5)
    facts = await semantic.query_facts(OWNER, "Tokyo")
    assert {f["predicate"] for f in facts} == {"known_for", "population"}

    # entity search matches subject or object
    entity_facts = await semantic.get_entity_facts(OWNER, "sushi")
    assert len(entity_facts) == 1
    assert entity_facts[0]["subject"] == "Tokyo"

    # confidence updates persist (stays above the 0.5 query threshold)
    (known_for,) = [f for f in facts if f["predicate"] == "known_for"]
    await semantic.update_fact(OWNER, known_for["id"], 0.6)
    updated = await semantic.query_facts(OWNER, "Tokyo")
    assert {f["confidence"] for f in updated if f["predicate"] == "known_for"} == {0.6}


# --------------------------------------------------------------------------
# working memory assembly
# --------------------------------------------------------------------------


@pytest.mark.scenario
async def test_working_memory_assembly_includes_tiers_and_budget() -> None:
    """Assembly merges recent turns and semantic facts under a budget."""
    backend = InMemoryMemoryBackend()
    episodic = EpisodicMemoryStore(backend)
    for i in range(4):
        await episodic.record(
            _entry(
                f"conversation turn {i} about the weather",
                role="user" if i % 2 == 0 else "assistant",
                minutes_ago=float(i),
                metadata={"type": "turn"},
            )
        )
    semantic = SemanticMemoryStore()
    await semantic.store_fact(OWNER, "Tokyo", "weather", "sunny", confidence=0.9)

    manager = WorkingMemoryManager(episodic=episodic, semantic=semantic)

    # semantic facts are found by entity mention in the query
    rich = await manager.assemble("Tokyo", 4000, owner_id=OWNER)
    assert len(rich) == 5  # 4 turns + 1 semantic fact
    assert all(entry.owner_id == OWNER for entry in rich)
    # semantic facts appear as synthetic system entries
    assert any(
        entry.role == "system" and "Tokyo weather sunny" in entry.content
        for entry in rich
    )

    # a tiny budget (system prompt eats it all) drops the semantic tier
    lean = await manager.assemble("Tokyo", 60, owner_id=OWNER)
    lean_facts = [e for e in lean if e.role == "system"]
    rich_facts = [e for e in rich if e.role == "system"]
    assert len(lean_facts) < len(rich_facts)
    assert len(lean) == 4  # turns only

    # other owners' memories never leak into the assembly
    await episodic.record(
        _entry("foreign owner weather chat", owner_id=OTHER_OWNER, metadata={"type": "turn"})
    )
    isolated = await manager.assemble("weather", 4000, owner_id=OWNER)
    assert all(entry.owner_id == OWNER for entry in isolated)


# --------------------------------------------------------------------------
# agent + memory cross-package pin
# --------------------------------------------------------------------------


@pytest.fixture
async def fake_gemini():
    calls: list[dict[str, Any]] = []

    async def generate_content(request: web.Request) -> web.Response:
        body = await request.json()
        calls.append(body)
        contents = body.get("contents", [])
        has_tool_result = any(
            "functionResponse" in part
            for turn in contents
            for part in turn.get("parts", [])
        )
        if has_tool_result:
            parts = [{"text": FINAL_ANSWER}]
        else:
            parts = [{"functionCall": {"name": "get_weather", "args": {"city": "Osaka"}}}]
        return web.json_response(
            {
                "candidates": [
                    {"content": {"role": "model", "parts": parts}, "finishReason": "STOP"}
                ],
                "usageMetadata": {
                    "promptTokenCount": 40,
                    "candidatesTokenCount": 8,
                    "totalTokenCount": 48,
                },
            }
        )

    app = web.Application()
    app.router.add_post("/v1beta/models/{model}:generateContent", generate_content)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    yield {"base": f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}", "calls": calls}  # noqa: SLF001
    await runner.cleanup()


@tool
async def get_weather(city: str) -> str:
    """Return the current weather for a city."""
    return f"Sunny, 24C ({city})"


class WeatherAgent(AgentBase):
    name = "weather_agent"
    system_prompt = "You answer weather questions using the get_weather tool."
    strategy = FunctionCallingStrategy()

    @property
    def tools(self) -> list[Any]:
        return [get_weather]


@pytest.mark.scenario
async def test_agent_history_from_working_memory_reaches_the_wire(
    fake_gemini: dict[str, Any],
) -> None:
    """Prior turns from working memory are visible in the LLM request."""
    backend = InMemoryMemoryBackend()
    episodic = EpisodicMemoryStore(backend)
    await episodic.record(_entry(PREV_USER, role="user", metadata={"type": "turn"}))
    await episodic.record(
        _entry(PREV_ASSISTANT, role="assistant", minutes_ago=1, metadata={"type": "turn"})
    )
    working = WorkingMemoryManager(episodic=episodic)

    client = GeminiClient(
        ClientConfig(
            provider="gemini",
            model="gemini-fake",
            api_key="test-key",
            api_base=fake_gemini["base"],
            timeout=15.0,
        )
    )
    executor = AgentExecutorImpl(llm=client, working_memory=working)
    result = await executor.run(WeatherAgent(), "What about Osaka?", user_id=OWNER)
    await client.close()

    assert result.is_ok(), str(result.unwrap_err())
    response = result.unwrap()
    assert FINAL_ANSWER in response.message
    assert response.tool_calls
    assert response.tool_calls[0].arguments == {"city": "Osaka"}

    # the first upstream request must carry the prior conversation turns
    first_body_text = str(fake_gemini["calls"][0])
    assert PREV_USER in first_body_text
    assert PREV_ASSISTANT in first_body_text
