"""Round-60 pins: RAG query engines (retriever / router / sub-question).

The three query engines orchestrate RAG (retrieval → postprocessing →
synthesis, routing, and query decomposition) and were untested.  The
audit found four defects, all fixed and pinned here:

- ``SubQuestionQueryEngine.query`` executed **every sub-question twice**
  (once for answers, once again just to sum tokens/cost) — doubling LLM
  and retrieval cost/latency.  Now a single pass.
- ``RouterQueryEngine`` treated an async callable router's *coroutine
  object* as a truthy routing result without awaiting it (unawaited
  coroutine + routing decision made on the wrong value).
- ``RouterQueryEngine.astream_query`` ignored the routed engine's real
  stream; it now proxies it (falling back to a single chunk when the
  engine has no stream).
- ``RetrieverQueryEngine`` crashed on nodes with ``content=None``
  (``Citation.text`` is a required str) and swallowed synthesizer
  errors silently — the fallback now logs the failure.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.ai.rag.query_engine import (
    RetrieverQueryEngine,
    RouterQueryEngine,
    SubQuestionQueryEngine,
)
from quadkit.contracts.ai.index import (
    QueryEngineError,
    QueryEngineResponse,
)
from quadkit.result import Err, Ok


class _FakeEngine:
    def __init__(
        self,
        answer: str = "answer",
        error: str | None = None,
        tokens: int = 0,
        cost: float = 0.0,
        stream_chunks: list[Any] | None = None,
    ) -> None:
        self.answer = answer
        self.error = error
        self.tokens = tokens
        self.cost = cost
        self.stream_chunks = stream_chunks
        self.calls = 0

    async def query(
        self, query: str, **kwargs: Any
    ) -> QueryEngineResponse | QueryEngineError:
        self.calls += 1
        if self.error is not None:
            return QueryEngineError(self.error)
        return QueryEngineResponse(
            answer=self.answer, tokens=self.tokens, cost=self.cost
        )

    async def astream_query(self, query: str, **kwargs: Any) -> Any:
        for chunk in self.stream_chunks or [QueryEngineResponse(answer=self.answer)]:
            yield chunk


class _Node:
    def __init__(self, node_id: str, content: str | None, score: float = 0.9) -> None:
        self.id = node_id
        self.content = content
        self.score = score


class _FakeRetriever:
    def __init__(
        self, nodes: list[Any] | None = None, error: Exception | None = None
    ) -> None:
        self.nodes = nodes or []
        self.error = error
        self.last_top_k: int | None = None

    async def retrieve(self, query: str, top_k: int = 10) -> Any:
        self.last_top_k = top_k
        if self.error is not None:
            return Err(self.error)
        return Ok(self.nodes)


class _FakePostprocessor:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error

    async def postprocess(self, nodes: list[Any]) -> Any:
        if self.error is not None:
            return Err(self.error)
        return Ok(nodes)


class _FakeSynthesizer:
    def __init__(
        self,
        answer: str = "synth",
        error: Exception | None = None,
        tokens: int = 0,
        cost: float = 0.0,
    ) -> None:
        self.answer = answer
        self.error = error
        self.tokens = tokens
        self.cost = cost

    async def synthesize(self, query: str, nodes: list[Any]) -> Any:
        if self.error is not None:
            return Err(self.error)
        return Ok(
            SimpleNamespace(answer=self.answer, tokens=self.tokens, cost=self.cost)
        )


class TestRouterQueryEngine:
    async def test_routes_to_matching_engine(self) -> None:
        router = SimpleNamespace(route=AsyncMock(return_value="sql"))
        sql_engine = _FakeEngine(answer="from-sql")
        engine = RouterQueryEngine(
            routers={"sql": router}, query_engines={"sql": sql_engine}
        )
        result = await engine.query("q")
        assert isinstance(result, QueryEngineResponse)
        assert result.answer == "from-sql"
        assert sql_engine.calls == 1

    async def test_predict_method_routers_supported(self) -> None:
        router = SimpleNamespace(predict=AsyncMock(return_value="vector"))
        vec_engine = _FakeEngine(answer="from-vector")
        engine = RouterQueryEngine(
            routers={"vector": router}, query_engines={"vector": vec_engine}
        )
        result = await engine.query("q")
        assert isinstance(result, QueryEngineResponse)
        assert result.answer == "from-vector"

    async def test_async_callable_router_is_awaited(self) -> None:
        async def async_router(query: str) -> str:
            return "sql"

        sql_engine = _FakeEngine(answer="routed-async")
        engine = RouterQueryEngine(
            routers={"sql": async_router}, query_engines={"sql": sql_engine}
        )
        result = await engine.query("q")
        assert isinstance(result, QueryEngineResponse)
        assert result.answer == "routed-async"
        assert sql_engine.calls == 1

    async def test_async_callable_router_failure_falls_through(self) -> None:
        """An un-awaited async router would swallow its exception (the
        coroutine stays truthy and the source would be selected anyway,
        bypassing the fall-through protection).  With the fix the
        exception is caught and routing falls through to the default."""

        async def broken_router(query: str) -> str:
            raise RuntimeError("router exploded")
            return "src"

        src_engine = _FakeEngine(answer="should-not-be-used")
        default = _FakeEngine(answer="default-handled")
        engine = RouterQueryEngine(
            routers={"src": broken_router},
            query_engines={"src": src_engine},
            default_engine=default,
        )
        result = await engine.query("q")
        assert isinstance(result, QueryEngineResponse)
        assert result.answer == "default-handled"
        assert src_engine.calls == 0
        assert default.calls == 1

    async def test_engine_error_passes_through(self) -> None:
        router = SimpleNamespace(route=AsyncMock(return_value="sql"))
        engine = RouterQueryEngine(
            routers={"sql": router}, query_engines={"sql": _FakeEngine(error="boom")}
        )
        result = await engine.query("q")
        assert isinstance(result, QueryEngineError)
        assert "boom" in str(result)

    async def test_first_truthy_router_wins(self) -> None:
        """Predicate semantics: the dict key of the first matching
        router is the route — the router's own return value only
        decides whether its source matched."""
        first = _FakeEngine(answer="first")
        second = _FakeEngine(answer="second")
        engine = RouterQueryEngine(
            routers={
                "first": SimpleNamespace(route=AsyncMock(return_value="yes")),
                "second": SimpleNamespace(route=AsyncMock(return_value="yes")),
            },
            query_engines={"first": first, "second": second},
        )
        result = await engine.query("q")
        assert isinstance(result, QueryEngineResponse)
        assert result.answer == "first"
        assert second.calls == 0

    async def test_failing_router_falls_through_to_next(self) -> None:
        bad = SimpleNamespace(route=AsyncMock(side_effect=RuntimeError("bad router")))
        good = SimpleNamespace(route=AsyncMock(return_value="vector"))
        vec_engine = _FakeEngine(answer="from-good")
        engine = RouterQueryEngine(
            routers={"bad": bad, "vector": good},
            query_engines={"vector": vec_engine},
        )
        result = await engine.query("q")
        assert isinstance(result, QueryEngineResponse)
        assert result.answer == "from-good"

    async def test_router_failure_log_excludes_query_source_and_error(
        self, monkeypatch
    ) -> None:
        import quadkit.ai.rag.query_engine.router_query_engine as router_module

        query_sentinel = "SENTINEL-sensitive-query"
        source_sentinel = "SENTINEL-private-source"
        error_sentinel = "SENTINEL-sensitive-router-error"
        mock_logger = MagicMock()
        monkeypatch.setattr(router_module, "logger", mock_logger)
        router = SimpleNamespace(
            route=AsyncMock(side_effect=RuntimeError(error_sentinel))
        )
        default = _FakeEngine(answer="fallback")
        engine = RouterQueryEngine(
            routers={source_sentinel: router},
            query_engines={},
            default_engine=default,
        )

        result = await engine.query(query_sentinel)

        assert isinstance(result, QueryEngineResponse)
        mock_logger.warning.assert_called_once_with(
            "router_failed", error_type="RuntimeError"
        )
        for sentinel in (query_sentinel, source_sentinel, error_sentinel):
            assert sentinel not in str(mock_logger.mock_calls)

    async def test_no_router_match_uses_default_route(self) -> None:
        router = SimpleNamespace(route=AsyncMock(return_value=""))
        default = _FakeEngine(answer="default-handled")
        engine = RouterQueryEngine(
            routers={"sql": router},
            query_engines={},
            default_engine=default,
        )
        result = await engine.query("q")
        assert isinstance(result, QueryEngineResponse)
        assert result.answer == "default-handled"

    async def test_no_router_match_without_default_is_error(self) -> None:
        router = SimpleNamespace(route=AsyncMock(return_value=""))
        engine = RouterQueryEngine(
            routers={"sql": router}, query_engines={"sql": _FakeEngine()}
        )
        result = await engine.query("q")
        assert isinstance(result, QueryEngineError)
        assert "default" in str(result)

    async def test_astream_query_proxies_engine_stream(self) -> None:
        router = SimpleNamespace(route=AsyncMock(return_value="sql"))
        chunks = [
            QueryEngineResponse(answer="chunk-1"),
            QueryEngineResponse(answer="chunk-2"),
            QueryEngineResponse(answer="chunk-3"),
        ]
        streaming = _FakeEngine(stream_chunks=chunks)
        engine = RouterQueryEngine(
            routers={"sql": router}, query_engines={"sql": streaming}
        )
        collected = [chunk async for chunk in engine.astream_query("q")]
        assert [c.answer for c in collected] == ["chunk-1", "chunk-2", "chunk-3"]

    async def test_astream_query_falls_back_to_single_chunk(self) -> None:
        router = SimpleNamespace(route=AsyncMock(return_value="sql"))
        plain = _FakeEngine(answer="one-shot")
        plain.astream_query = None  # type: ignore[method-assign]
        engine = RouterQueryEngine(
            routers={"sql": router}, query_engines={"sql": plain}
        )
        collected = [chunk async for chunk in engine.astream_query("q")]
        assert len(collected) == 1
        assert collected[0].answer == "one-shot"

    async def test_astream_query_yields_error_without_engine(self) -> None:
        router = SimpleNamespace(route=AsyncMock(return_value="missing"))
        engine = RouterQueryEngine(routers={"sql": router}, query_engines={})
        collected = [chunk async for chunk in engine.astream_query("q")]
        assert len(collected) == 1
        assert isinstance(collected[0], QueryEngineError)


class TestSubQuestionQueryEngine:
    async def test_each_sub_question_runs_exactly_once(self) -> None:
        """The double-execution defect: tokens/cost must come from the
        single answer pass, not a second pass over all engines."""
        engines = {
            "docs": _FakeEngine(answer="a1", tokens=10, cost=0.01),
            "web": _FakeEngine(answer="a2", tokens=20, cost=0.02),
        }
        llm = MagicMock(
            complete=AsyncMock(
                return_value=SimpleNamespace(content="a docs question\na web question")
            )
        )
        engine = SubQuestionQueryEngine(query_engines=engines, llm_client=llm)
        result = await engine.query("compare")
        assert isinstance(result, QueryEngineResponse)
        assert engines["docs"].calls == 1
        assert engines["web"].calls == 1
        assert result.answer == "a1 a2"
        assert result.tokens == 30
        assert result.cost == pytest.approx(0.03)

    async def test_without_llm_runs_query_once_on_default_engine(self) -> None:
        engine_obj = _FakeEngine(answer="direct", tokens=5, cost=0.001)
        engine = SubQuestionQueryEngine(query_engines={"docs": engine_obj})
        result = await engine.query("the question")
        assert isinstance(result, QueryEngineResponse)
        assert result.answer == "direct"
        assert engine_obj.calls == 1

    async def test_failed_sub_question_is_skipped(self) -> None:
        engines = {
            "docs": _FakeEngine(error="docs down"),
            "web": _FakeEngine(answer="web-only"),
        }
        llm = MagicMock(
            complete=AsyncMock(
                return_value=SimpleNamespace(content="a docs q\na web q")
            )
        )
        engine = SubQuestionQueryEngine(query_engines=engines, llm_client=llm)
        result = await engine.query("compare")
        assert isinstance(result, QueryEngineResponse)
        assert result.answer == "web-only"

    async def test_all_sub_questions_fail_echoes_query(self) -> None:
        engine_obj = _FakeEngine(error="down")
        engine = SubQuestionQueryEngine(query_engines={"docs": engine_obj})
        result = await engine.query("the question")
        assert isinstance(result, QueryEngineResponse)
        assert result.answer == "the question"

    async def test_max_sub_questions_caps_decomposition(self) -> None:
        engine_obj = _FakeEngine(answer="x")
        five = "\n".join(f"q{i} in docs" for i in range(5))
        llm = MagicMock(complete=AsyncMock(return_value=SimpleNamespace(content=five)))
        engine = SubQuestionQueryEngine(
            query_engines={"docs": engine_obj}, llm_client=llm, max_sub_questions=2
        )
        await engine.query("compare")
        assert engine_obj.calls == 2

    async def test_llm_failure_falls_back_to_whole_query(self) -> None:
        engine_obj = _FakeEngine(answer="fallback")
        llm = MagicMock(complete=AsyncMock(side_effect=RuntimeError("llm down")))
        engine = SubQuestionQueryEngine(
            query_engines={"docs": engine_obj}, llm_client=llm
        )
        result = await engine.query("the question")
        assert isinstance(result, QueryEngineResponse)
        assert engine_obj.calls == 1


class TestRetrieverQueryEngine:
    def _engine(
        self,
        nodes: list[Any] | None = None,
        synthesizer: _FakeSynthesizer | None = None,
        retriever_error: Exception | None = None,
        postprocessor_error: Exception | None = None,
    ) -> RetrieverQueryEngine:
        retriever = _FakeRetriever(nodes=nodes or [], error=retriever_error)
        postprocessors = (
            [_FakePostprocessor(error=postprocessor_error)]
            if postprocessor_error is not None
            else []
        )
        return RetrieverQueryEngine(
            retriever=retriever,
            postprocessors=postprocessors,
            synthesizer=synthesizer,
        )

    async def test_happy_path_synthesizes_with_citations(self) -> None:
        nodes = [_Node("n1", "doc one", 0.9), _Node("n2", "doc two", 0.8)]
        engine = self._engine(
            nodes=nodes, synthesizer=_FakeSynthesizer(tokens=7, cost=0.01)
        )
        result = await engine.query("q", top_k=3)
        assert isinstance(result, QueryEngineResponse)
        assert result.answer == "synth"
        assert result.tokens == 7
        assert result.cost == pytest.approx(0.01)
        assert [c.node_id for c in result.citations] == ["n1", "n2"]
        assert result.citations[0].text == "doc one"

    async def test_nodes_with_none_content_do_not_crash(self) -> None:
        nodes = [_Node("n1", None, 0.9), _Node("n2", "real", 0.8)]
        engine = self._engine(nodes=nodes)
        result = await engine.query("q")
        assert isinstance(result, QueryEngineResponse)
        assert result.citations[0].text == ""
        assert result.citations[1].text == "real"

    async def test_canonical_rag_search_result_nodes(self) -> None:
        """``VectorStoreIndex`` retrievers yield ``RAGSearchResult`` nodes.

        Regression: the citation loop assumed ``.content``/``.id``
        attributes that ``RAGSearchResult`` does not carry (its text is
        exposed through ``.document``/``.text``).  Querying over such
        nodes used to fail with ``QueryEngineError``.
        """
        from quadkit.contracts.ai.vector import Document, RAGSearchResult

        nodes = [
            RAGSearchResult(
                document=Document(text="doc one", id="d1"),
                score=0.9,
                rank=1,
            ),
            RAGSearchResult(
                document=Document(text="doc two"),
                score=0.8,
                rank=2,
            ),
        ]
        engine = self._engine(nodes=nodes)
        result = await engine.query("q")
        assert isinstance(result, QueryEngineResponse)
        assert [c.node_id for c in result.citations] == ["d1", ""]
        assert [c.text for c in result.citations] == ["doc one", "doc two"]

    async def test_synthesizer_error_degrades_to_query_with_sanitized_log(
        self, monkeypatch
    ) -> None:
        import quadkit.ai.rag.query_engine.retriever_query_engine as retriever_module

        query_sentinel = "SENTINEL-sensitive-query"
        error_sentinel = "SENTINEL-sensitive-synthesis-error"
        mock_logger = MagicMock()
        monkeypatch.setattr(retriever_module, "logger", mock_logger)
        nodes = [_Node("n1", "doc", 0.9)]
        engine = self._engine(
            nodes=nodes,
            synthesizer=_FakeSynthesizer(error=RuntimeError(error_sentinel)),
        )
        result = await engine.query(query_sentinel)

        assert isinstance(result, QueryEngineResponse)
        assert result.answer == query_sentinel
        mock_logger.error.assert_called_once_with(
            "synthesis_failed", error_type="RuntimeError"
        )
        assert query_sentinel not in str(mock_logger.mock_calls)
        assert error_sentinel not in str(mock_logger.mock_calls)

    async def test_retrieval_error_returns_sanitized_engine_error(self) -> None:
        sentinel = "SENTINEL-sensitive-store-error"
        engine = self._engine(retriever_error=RuntimeError(sentinel))

        result = await engine.query("q")

        assert isinstance(result, QueryEngineError)
        assert "RuntimeError" in str(result)
        assert sentinel not in str(result)

    async def test_postprocessor_error_returns_sanitized_engine_error(self) -> None:
        sentinel = "SENTINEL-sensitive-postprocessor-error"
        nodes = [_Node("n1", "doc", 0.9)]
        engine = self._engine(nodes=nodes, postprocessor_error=RuntimeError(sentinel))

        result = await engine.query("q")

        assert isinstance(result, QueryEngineError)
        assert "RuntimeError" in str(result)
        assert sentinel not in str(result)

    async def test_without_synthesizer_answer_is_query(self) -> None:
        nodes = [_Node("n1", "doc", 0.9)]
        engine = self._engine(nodes=nodes)
        result = await engine.query("q")
        assert isinstance(result, QueryEngineResponse)
        assert result.answer == "q"
        assert result.tokens == 0
