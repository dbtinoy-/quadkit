"""Round-62 pins: pipeline stage implementations (retrieval / synthesis / quality).

The stage classes the executor orchestrates were untested.  The audit
found one live defect and one misleading API surface, both fixed and
pinned here; the rest of the behaviour is pinned to prevent regressions:

- ``RetrievalStage`` scored mock chunks with ``1.0 - i * 0.1`` — with
  ``top_k > 11`` the score went negative and ``ContextChunk``'s [0, 1]
  validation raised, turning a configured pipeline into a hard stage
  failure.  Scores are now clamped.
- ``RetrievalStage`` accepted a ``vector_store`` constructor argument
  that was never used — a silent-fake API.  The parameter is removed
  (no caller in the repo passed it).
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.ai.rag.chunking import Chunk
from quadkit.ai.rag.config import (
    QualityAssuranceConfig,
    RetrievalConfig,
)
from quadkit.ai.rag.pipeline.stages.quality import QualityAssuranceStage
from quadkit.ai.rag.pipeline.stages.retrieval import RetrievalStage
from quadkit.ai.rag.pipeline.stages.synthesis import SynthesisStage
from quadkit.ai.rag.pipeline.types import PipelineContext
from quadkit.ai.rag.synthesis import (
    ContextChunk,
    QualityMetrics,
    SynthesisConfig,
    SynthesisResult,
    SynthesisStrategy,
)


def _chunk(text: str = "chunk text", source: str = "doc-1") -> Chunk:
    return Chunk(text=text, source=source, chunk_index=0)


def _ctx(chunks: list[Chunk] | None = None) -> PipelineContext:
    return PipelineContext(query="test query", chunks=chunks or [])


class _BrokenLLM:
    """LLM client whose every completion fails."""

    def __init__(self) -> None:
        self.complete = AsyncMock(side_effect=RuntimeError("llm down"))


class TestRetrievalStage:
    async def test_retrieves_with_rank_descending_scores(self) -> None:
        config = RetrievalConfig(top_k=3)
        stage = RetrievalStage(config=config)
        first = Chunk(
            text="doc-0",
            source="ignored",
            chunk_index=0,
            metadata={"source": "meta-source"},
        )
        rest = [_chunk(f"doc-{i}") for i in range(1, 5)]
        ctx = await stage.process(_ctx([first, *rest]))
        assert len(ctx.retrieved_chunks) == 3
        assert [c.rank for c in ctx.retrieved_chunks] == [0, 1, 2]
        scores = [c.score for c in ctx.retrieved_chunks]
        assert scores == sorted(scores, reverse=True)
        # Source comes from chunk metadata, with positional fallback.
        assert ctx.retrieved_chunks[0].source == "meta-source"
        assert ctx.retrieved_chunks[1].source == "chunk_1"

    async def test_top_k_above_eleven_does_not_crash(self) -> None:
        """Regression: score = 1.0 - i*0.1 went negative at i >= 11 and
        ContextChunk validation raised, failing the whole stage."""
        config = RetrievalConfig(top_k=15)
        stage = RetrievalStage(config=config)
        ctx = await stage.process(_ctx([_chunk() for _ in range(15)]))
        assert len(ctx.retrieved_chunks) == 15
        assert all(0.0 <= c.score <= 1.0 for c in ctx.retrieved_chunks)
        assert ctx.retrieved_chunks[-1].score == 0.0

    async def test_no_chunks_yields_empty_with_warning(self) -> None:
        stage = RetrievalStage(config=RetrievalConfig())
        ctx = await stage.process(_ctx([]))
        assert ctx.retrieved_chunks == []
        assert ctx.has_warnings

    async def test_disabled_stage_is_noop(self) -> None:
        stage = RetrievalStage(config=RetrievalConfig(enabled=False))
        ctx = await stage.process(_ctx([_chunk()]))
        assert ctx.retrieved_chunks == []
        assert not ctx.has_warnings

    def test_vector_store_parameter_removed(self) -> None:
        """The unused vector_store constructor argument was a silent-fake
        API (accepted, never used) — the regression is its absence."""
        with pytest.raises(TypeError):
            RetrievalStage(config=RetrievalConfig(), vector_store=object())


class TestSynthesisStage:
    async def test_direct_strategy_synthesizes(self) -> None:
        config = SynthesisConfig(strategy=SynthesisStrategy.DIRECT)
        stage = SynthesisStage(config=config)
        ctx = _ctx()
        ctx.retrieved_chunks = [
            ContextChunk(text="first fact", source="a"),
            ContextChunk(text="second fact", source="b"),
        ]
        result = await stage.process(ctx)
        assert result.synthesis_result is not None
        assert "first fact" in result.synthesis_result.response
        assert result.synthesis_result.query == "test query"
        assert not result.has_warnings

    async def test_no_chunks_skips_with_warning(self) -> None:
        stage = SynthesisStage(config=SynthesisConfig())
        ctx = await stage.process(_ctx())
        assert ctx.synthesis_result is None
        assert ctx.has_warnings

    async def test_disabled_stage_is_noop(self) -> None:
        stage = SynthesisStage(config=SynthesisConfig(enabled=False))
        ctx = _ctx()
        ctx.retrieved_chunks = [ContextChunk(text="x", source="a")]
        result = await stage.process(ctx)
        assert result.synthesis_result is None

    async def test_uses_optimized_chunks_when_present(self) -> None:
        config = SynthesisConfig(strategy=SynthesisStrategy.DIRECT)
        stage = SynthesisStage(config=config)
        ctx = _ctx()
        ctx.retrieved_chunks = [ContextChunk(text="raw chunk", source="r")]
        ctx.optimized_chunks = [ContextChunk(text="optimized chunk", source="o")]
        result = await stage.process(ctx)
        assert "optimized chunk" in result.synthesis_result.response
        assert "raw chunk" not in result.synthesis_result.response

    async def test_fallback_strategy_on_llm_failure(self) -> None:
        config = SynthesisConfig(
            strategy=SynthesisStrategy.HYBRID,
            error_strategy="fallback",
            fallback_strategy=SynthesisStrategy.DIRECT,
        )
        stage = SynthesisStage(config=config, llm_client=_BrokenLLM())
        ctx = _ctx()
        ctx.retrieved_chunks = [
            ContextChunk(text="solid fact one", source="a"),
            ContextChunk(text="solid fact two", source="b"),
        ]
        result = await stage.process(ctx)
        assert result.synthesis_result is not None
        assert result.synthesis_result.response  # direct fallback produced text
        assert any("fallback" in w for w in result.warnings)

    async def test_error_propagates_with_fallback_cause_when_both_fail(self) -> None:
        config = SynthesisConfig(
            strategy=SynthesisStrategy.HYBRID,
            error_strategy="fallback",
            fallback_strategy=SynthesisStrategy.ABSTRACTIVE,  # also needs LLM
        )
        stage = SynthesisStage(config=config, llm_client=_BrokenLLM())
        ctx = _ctx()
        ctx.retrieved_chunks = [ContextChunk(text="fact", source="a")]
        with pytest.raises((ValueError, RuntimeError)) as excinfo:
            await stage.process(ctx)
        # Keep a useful cause-chain marker without exposing provider text.
        cause = excinfo.value.__cause__
        assert cause is not None
        assert str(cause) == "Fallback synthesis failed (RuntimeError)"
        assert "llm down" not in str(cause)
        assert ctx.synthesis_result is None


class _FakeScorer:
    def __init__(self, metrics: QualityMetrics) -> None:
        self._metrics = metrics
        self.calls = 0

    async def calculate_quality_metrics(
        self, query: str, response: str, chunks: Any
    ) -> QualityMetrics:
        self.calls += 1
        return self._metrics


def _result_with(query: str = "q", response: str = "answer") -> SynthesisResult:
    return SynthesisResult(
        query=query,
        response=response,
        strategy=SynthesisStrategy.DIRECT,
        context_chunks=[ContextChunk(text="fact", source="a")],
    )


class TestQualityAssuranceStage:
    async def test_good_metrics_recorded_without_issues(self) -> None:
        stage = QualityAssuranceStage(config=QualityAssuranceConfig())
        good = QualityMetrics(
            faithfulness=0.95, relevance=0.9, coherence=0.9, confidence=0.9
        )
        stage.confidence_scorer = _FakeScorer(good)  # type: ignore[assignment]
        ctx = _ctx()
        ctx.synthesis_result = _result_with()
        result = await stage.process(ctx)
        assert result.quality_metrics is not None
        assert result.quality_metrics.faithfulness == 0.95
        # The synthesis result carries the metrics too.
        assert ctx.synthesis_result.quality_metrics is good
        assert not result.has_warnings

    async def test_low_faithfulness_warns(self) -> None:
        stage = QualityAssuranceStage(config=QualityAssuranceConfig())
        bad = QualityMetrics(
            faithfulness=0.2, relevance=0.9, coherence=0.9, confidence=0.9
        )
        stage.confidence_scorer = _FakeScorer(bad)  # type: ignore[assignment]
        ctx = _ctx()
        ctx.synthesis_result = _result_with()
        result = await stage.process(ctx)
        assert result.quality_metrics is not None
        assert any("faithfulness" in w for w in result.warnings)

    async def test_reject_low_quality_raises(self) -> None:
        config = QualityAssuranceConfig()
        config.reject_low_quality = True
        stage = QualityAssuranceStage(config=config)
        bad = QualityMetrics(
            faithfulness=0.1, relevance=0.1, coherence=0.9, confidence=0.1
        )
        stage.confidence_scorer = _FakeScorer(bad)  # type: ignore[assignment]
        ctx = _ctx()
        ctx.synthesis_result = _result_with()
        with pytest.raises(ValueError, match="quality below threshold"):
            await stage.process(ctx)

    async def test_hallucination_flag_warns(self) -> None:
        stage = QualityAssuranceStage(config=QualityAssuranceConfig())
        hallucinated = QualityMetrics(
            faithfulness=0.9,
            relevance=0.9,
            coherence=0.9,
            confidence=0.9,
            has_hallucinations=True,
            hallucination_count=2,
        )
        stage.confidence_scorer = _FakeScorer(hallucinated)  # type: ignore[assignment]
        ctx = _ctx()
        ctx.synthesis_result = _result_with()
        result = await stage.process(ctx)
        assert any("Hallucinations detected" in w for w in result.warnings)

    async def test_no_synthesis_result_warns_and_returns(self) -> None:
        stage = QualityAssuranceStage(config=QualityAssuranceConfig())
        ctx = await stage.process(_ctx())
        assert ctx.quality_metrics is None
        assert ctx.has_warnings

    async def test_disabled_stage_is_noop(self) -> None:
        stage = QualityAssuranceStage(config=QualityAssuranceConfig(enabled=False))
        ctx = _ctx()
        ctx.synthesis_result = _result_with()
        result = await stage.process(ctx)
        assert result.quality_metrics is None
        assert not result.has_warnings


async def test_pipeline_stage_logs_omit_request_ids_and_sensitive_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import quadkit.ai.rag.pipeline.stages.quality as quality_module
    import quadkit.ai.rag.pipeline.stages.retrieval as retrieval_module
    import quadkit.ai.rag.pipeline.stages.synthesis as synthesis_module

    private_request_id = "PRIVATE_RAG_REQUEST_ID_SENTINEL"
    private_query = "PRIVATE_RAG_QUERY_SENTINEL"
    logger = MagicMock()
    for module in (quality_module, retrieval_module, synthesis_module):
        monkeypatch.setattr(module, "logger", logger)

    context = PipelineContext(query=private_query, chunks=[_chunk()])
    context.request_id = private_request_id
    context = await RetrievalStage(config=RetrievalConfig()).process(context)
    context = await SynthesisStage(
        config=SynthesisConfig(strategy=SynthesisStrategy.DIRECT)
    ).process(context)
    quality = QualityAssuranceStage(config=QualityAssuranceConfig())
    quality.confidence_scorer = _FakeScorer(
        QualityMetrics(
            faithfulness=0.95,
            relevance=0.9,
            coherence=0.9,
            confidence=0.9,
        )
    )  # type: ignore[assignment]
    await quality.process(context)

    logged = repr(logger.mock_calls)
    assert private_request_id not in logged
    assert private_query not in logged
