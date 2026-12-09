"""Unit tests for the reasoning package.

Covers MultiHopReasoner (hop flow, stop conditions, context handling,
initial_context wiring), the multi_hop_reason registry entrypoint,
QueryDecomposer sub-question list parsing + initial_context,
IterativeRefinementReasoner initial_context, and the shared
extract_context_texts helper.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.ai.rag.reasoning import (
    MultiHopReasoner,
    multi_hop_reason,
)
from quadkit.ai.rag.reasoning.base import extract_context_texts
from quadkit.ai.rag.reasoning.decomposition import QueryDecomposer
from quadkit.ai.rag.reasoning.iterative import IterativeRefinementReasoner

# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class _ScriptedLLM:
    """LLM fake returning queued responses, recording prompts."""

    def __init__(self, responses: list[str]) -> None:
        self.responses = list(responses)
        self.prompts: list[str] = []
        self.calls: list[dict[str, Any]] = []

    async def complete(self, messages: list[Any], **kwargs: Any) -> MagicMock:
        self.calls.append(kwargs)
        user = messages[-1]
        self.prompts.append(user.content)
        response = MagicMock()
        response.content = self.responses.pop(0)
        result = MagicMock()
        result.is_err.return_value = False
        result.unwrap.return_value = response
        return result


def _hop_response(
    answer: str,
    confidence: float,
    is_final: bool = True,
    next_question: str | None = None,
) -> str:
    text = (
        "REASONING: considered the context\n"
        f"ANSWER: {answer}\n"
        f"CONFIDENCE: {confidence}\n"
        f"IS_FINAL: {'yes' if is_final else 'no'}\n"
    )
    if next_question:
        text += f"NEXT_QUESTION: {next_question}\n"
    return text


class _FakeSearchEngine:
    """Structural SearchEngineProtocol fake recording queries."""

    def __init__(self, docs: list[Any] | None = None) -> None:
        self.docs = docs if docs is not None else [{"content": "retrieved doc"}]
        self.queries: list[str] = []
        self.limits: list[int | None] = []

    async def search(
        self,
        query: str,
        index: str = "default",
        filters: dict[str, Any] | None = None,
        sort: list[dict[str, str]] | None = None,
        limit: int | None = None,
        offset: int | None = None,
    ) -> list[Any]:
        self.queries.append(query)
        self.limits.append(limit)
        return list(self.docs)


def _make_reasoner(
    llm: _ScriptedLLM,
    store: _FakeSearchEngine,
    **kwargs: Any,
) -> MultiHopReasoner:
    return MultiHopReasoner(llm_client=llm, vector_store=store, **kwargs)


# ---------------------------------------------------------------------------
# MultiHopReasoner — hop flow
# ---------------------------------------------------------------------------


class TestMultiHopFlow:
    """Single-hop, multi-hop, and stop conditions."""

    @pytest.mark.asyncio
    async def test_single_hop_final(self) -> None:
        llm = _ScriptedLLM([_hop_response("Paris", 0.9)])
        store = _FakeSearchEngine()
        reasoner = _make_reasoner(llm, store)

        result = await reasoner.reason("Capital of France?")

        assert result.total_hops == 1
        assert result.final_answer == "Paris"
        assert result.overall_confidence == pytest.approx(0.9)
        assert result.steps[0].question == "Capital of France?"
        assert result.steps[0].metadata["num_docs"] == 1
        assert result.metadata["max_hops"] == 3
        assert store.queries == ["Capital of France?"]
        assert store.limits == [3]

    @pytest.mark.asyncio
    async def test_two_hop_follows_next_question(self) -> None:
        llm = _ScriptedLLM(
            [
                _hop_response(
                    "France is in Europe",
                    0.9,
                    is_final=False,
                    next_question="Capital of France?",
                ),
                _hop_response("Paris", 0.95),
            ]
        )
        store = _FakeSearchEngine()
        reasoner = _make_reasoner(llm, store)

        result = await reasoner.reason("Where is the capital of France?")

        assert result.total_hops == 2
        assert store.queries == [
            "Where is the capital of France?",
            "Capital of France?",
        ]
        assert result.steps[1].question == "Capital of France?"
        assert result.final_answer == "Paris"
        assert result.overall_confidence == pytest.approx(0.925)
        # The second hop prompt carries the previous step.
        assert "Previous Reasoning Steps" in llm.prompts[1]
        assert "France is in Europe" in llm.prompts[1]

    @pytest.mark.asyncio
    async def test_stops_on_low_confidence(self) -> None:
        llm = _ScriptedLLM(
            [_hop_response("maybe", 0.2, is_final=False, next_question="More?")]
        )
        store = _FakeSearchEngine()
        reasoner = _make_reasoner(llm, store, confidence_threshold=0.5)

        result = await reasoner.reason("Q?")

        assert result.total_hops == 1
        assert store.queries == ["Q?"]  # no second retrieval

    @pytest.mark.asyncio
    async def test_stops_when_next_question_repeats(self) -> None:
        llm = _ScriptedLLM(
            [_hop_response("a", 0.9, is_final=False, next_question="Same?")]
        )
        store = _FakeSearchEngine()
        reasoner = _make_reasoner(llm, store)

        result = await reasoner.reason("Same?")
        assert result.total_hops == 1

    @pytest.mark.asyncio
    async def test_stops_without_next_question(self) -> None:
        llm = _ScriptedLLM([_hop_response("a", 0.9, is_final=False)])
        store = _FakeSearchEngine()
        reasoner = _make_reasoner(llm, store)

        result = await reasoner.reason("Q?")
        assert result.total_hops == 1

    @pytest.mark.asyncio
    async def test_max_hops_limit(self) -> None:
        llm = _ScriptedLLM(
            [
                _hop_response("a1", 0.9, is_final=False, next_question="q2"),
                _hop_response("a2", 0.9, is_final=False, next_question="q3"),
                _hop_response("a3", 0.9, is_final=False, next_question="q4"),
            ]
        )
        store = _FakeSearchEngine()
        reasoner = _make_reasoner(llm, store, max_hops=3)

        result = await reasoner.reason("q1")
        assert result.total_hops == 3
        assert store.queries == ["q1", "q2", "q3"]
        assert len(llm.calls) == 3

    @pytest.mark.asyncio
    async def test_llm_error_propagates(self) -> None:
        llm = MagicMock()

        async def boom(*args: Any, **kwargs: Any) -> MagicMock:
            result = MagicMock()
            result.is_err.return_value = True
            result.unwrap_err.return_value = RuntimeError("llm down")
            return result

        llm.complete = AsyncMock(side_effect=boom)
        store = _FakeSearchEngine()
        reasoner = _make_reasoner(llm, store)  # type: ignore[arg-type]

        with pytest.raises(RuntimeError, match="llm down"):
            await reasoner.reason("Q?")

    @pytest.mark.asyncio
    async def test_final_answer_fallback_when_empty(self) -> None:
        llm = _ScriptedLLM(
            ["REASONING: nothing\nANSWER: \nCONFIDENCE: 0.9\nIS_FINAL: yes\n"]
        )
        store = _FakeSearchEngine()
        reasoner = _make_reasoner(llm, store)

        result = await reasoner.reason("Q?")
        assert result.final_answer == "Unable to generate final answer."


# ---------------------------------------------------------------------------
# MultiHopReasoner — context handling
# ---------------------------------------------------------------------------


class TestMultiHopContext:
    """Retrieved documents and initial_context wiring."""

    @pytest.mark.asyncio
    async def test_document_shapes_in_prompt(self) -> None:
        docs = [
            SimpleNamespace(content="obj text"),
            {"content": "dict text"},
            "plain text",
            {"title": "no content here"},
            SimpleNamespace(content=None),
        ]
        llm = _ScriptedLLM([_hop_response("a", 0.9)])
        store = _FakeSearchEngine(docs=docs)
        reasoner = _make_reasoner(llm, store)

        result = await reasoner.reason("Q?")

        prompt = llm.prompts[0]
        assert "obj text" in prompt
        assert "dict text" in prompt
        assert "plain text" in prompt
        assert "no content here" not in prompt
        # num_docs counts raw docs, not just extractable ones.
        assert result.steps[0].metadata["num_docs"] == 5

    @pytest.mark.asyncio
    async def test_initial_context_in_first_hop_only(self) -> None:
        llm = _ScriptedLLM(
            [
                _hop_response("a", 0.9, is_final=False, next_question="q2"),
                _hop_response("final", 0.9),
            ]
        )
        store = _FakeSearchEngine()
        reasoner = _make_reasoner(llm, store)

        await reasoner.reason(
            "q1", initial_context=["seed knowledge", {"content": "dict seed"}]
        )

        assert "seed knowledge" in llm.prompts[0]
        assert "dict seed" in llm.prompts[0]
        assert "seed knowledge" not in llm.prompts[1]

    @pytest.mark.asyncio
    async def test_empty_retrieval_still_reasons(self) -> None:
        llm = _ScriptedLLM([_hop_response("from memory", 0.6)])
        store = _FakeSearchEngine(docs=[])
        reasoner = _make_reasoner(llm, store)

        result = await reasoner.reason("Q?")
        assert result.total_hops == 1
        assert result.steps[0].metadata["num_docs"] == 0
        assert "Retrieved Context:" in llm.prompts[0]


# ---------------------------------------------------------------------------
# multi_hop_reason entrypoint
# ---------------------------------------------------------------------------


class TestMultiHopEntryPoint:
    @pytest.mark.asyncio
    async def test_entrypoint_dispatches_via_registry(self) -> None:
        llm = _ScriptedLLM([_hop_response("via registry", 0.8)])
        store = _FakeSearchEngine()

        result = await multi_hop_reason("Q?", llm, store)

        assert result.final_answer == "via registry"
        assert result.total_hops == 1
        assert store.queries == ["Q?"]


# ---------------------------------------------------------------------------
# QueryDecomposer — list parsing + initial_context
# ---------------------------------------------------------------------------


def _decompose_llm(sub_question_text: str) -> MagicMock:
    """LLM fake for the decomposer: sub-question list first, then answers."""
    responses: list[str] = []

    async def complete(messages: list[Any], **kwargs: Any) -> MagicMock:
        user = messages[-1].content
        if "break down" in user.lower():
            responses.append(sub_question_text)
        else:
            responses.append("Answer for: " + user[:20])
        response = MagicMock()
        response.content = responses.pop(0)
        result = MagicMock()
        result.is_err.return_value = False
        result.unwrap.return_value = response
        return result

    llm = MagicMock()
    llm.complete = AsyncMock(side_effect=complete)
    return llm


class TestDecompositionParsing:
    @pytest.mark.asyncio
    async def test_numbered_and_bulleted_markers(self) -> None:
        text = (
            "1. What is Python?\n"
            "2) What are its features?\n"
            "- How fast is it?\n"
            "• Note: use 3.2 for the benchmark\n"
        )
        llm = _decompose_llm(text)
        store = _FakeSearchEngine()
        decomposer = QueryDecomposer(llm_client=llm, vector_store=store)

        result = await decomposer.reason("Python overview")

        questions = [s.question for s in result.steps]
        assert "What is Python?" in questions
        assert "What are its features?" in questions
        assert "How fast is it?" in questions
        # Periods inside the question text must survive marker stripping.
        assert "Note: use 3.2 for the benchmark" in questions

    @pytest.mark.asyncio
    async def test_period_inside_numbered_question_preserved(self) -> None:
        text = "1. What version of Python is 3.5?\n2. When did it release?\n"
        llm = _decompose_llm(text)
        store = _FakeSearchEngine()
        decomposer = QueryDecomposer(llm_client=llm, vector_store=store)

        result = await decomposer.reason("Python versions")
        assert "What version of Python is 3.5?" in [s.question for s in result.steps]

    @pytest.mark.asyncio
    async def test_initial_context_in_sub_query_prompts(self) -> None:
        llm = _ScriptedLLM(
            [
                "1. Sub question one?",
                "concise answer one",
                "synthesized answer",
            ]
        )
        store = _FakeSearchEngine()
        decomposer = QueryDecomposer(llm_client=llm, vector_store=store)

        await decomposer.reason("Q?", initial_context=["seed fact"])

        # The sub-query answering prompt (2nd call) carries the seed.
        assert "seed fact" in llm.prompts[1]
        assert "retrieved doc" in llm.prompts[1]


# ---------------------------------------------------------------------------
# IterativeRefinementReasoner — initial_context
# ---------------------------------------------------------------------------


class TestIterativeInitialContext:
    @pytest.mark.asyncio
    async def test_initial_context_in_prompt(self) -> None:
        llm = _ScriptedLLM(
            [
                "initial answer",
                "Critique: better now\nRefined Answer: refined answer",
            ]
        )
        store = _FakeSearchEngine()
        reasoner = IterativeRefinementReasoner(
            llm_client=llm, vector_store=store, max_iterations=2
        )

        result = await reasoner.reason("Q?", initial_context=["seed context"])

        assert "seed context" in llm.prompts[0]
        assert "retrieved doc" in llm.prompts[0]
        assert result.final_answer == "refined answer"


# ---------------------------------------------------------------------------
# extract_context_texts helper
# ---------------------------------------------------------------------------


class TestChainOfThoughtContext:
    @pytest.mark.asyncio
    async def test_none_content_docs_skipped(self) -> None:
        from quadkit.ai.rag.reasoning import ChainOfThoughtReasoner

        llm = _ScriptedLLM(
            ["Thought 1: considering\nThought 2: concluding\nANSWER: done"]
        )
        reasoner = ChainOfThoughtReasoner(llm_client=llm)

        await reasoner.reason(
            "Q?", initial_context=[SimpleNamespace(content=None), "real context"]
        )

        # The old inline block would have emitted "[1] None" into the prompt.
        assert "real context" in llm.prompts[0]
        assert "None" not in llm.prompts[0]


class TestExtractContextTexts:
    def test_various_shapes(self) -> None:
        docs = [
            SimpleNamespace(content="obj"),
            {"content": "dict"},
            "plain",
            {"other": "skipped"},
            SimpleNamespace(content=None),
            42,
        ]
        assert extract_context_texts(docs) == ["obj", "dict", "plain"]

    def test_none_and_empty(self) -> None:
        assert extract_context_texts(None) == []
        assert extract_context_texts([]) == []
