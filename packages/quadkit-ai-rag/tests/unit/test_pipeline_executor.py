"""Round-61 pins: pipeline executor error strategies and parallel execution.

``PipelineExecutor`` orchestrates every RAG pipeline stage, but its error
strategies (RETRY / SKIP / FAIL_FAST / FALLBACK) and ``execute_parallel``
were untested.  The audit found four defects, all fixed and pinned here:

- The success-path log indexed ``stage_metrics[...]`` with ``[-1]``; a
  stage returning a *new* context (no metric for itself) raised
  ``IndexError`` inside the success path, which the error handler then
  mis-reported as a stage failure.
- ``execute_parallel`` merged results with ``context = result`` — the
  last returning stage's context silently discarded every other stage's
  work.  State from returned copies is now merged back (identity-guarded,
  so ``dataclasses.replace``-style shared lists don't duplicate).
- ``execute_parallel`` swallowed ``FAIL_FAST`` failures (recorded the
  error and returned normally) while sequential ``execute`` raised —
  the strategy is now honoured in both paths.
- ``ErrorStrategy.FALLBACK`` was declared but unhandled, silently hitting
  the "unknown strategy" fallthrough; it now shares the documented
  graceful-degradation behaviour.
"""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from quadkit.ai.rag.pipeline.executor import PipelineExecutor
from quadkit.ai.rag.pipeline.types import (
    ErrorStrategy,
    PipelineContext,
    PipelineExecutionError,
    StageStatus,
)


class _Stage:
    """Configurable fake stage."""

    def __init__(
        self,
        name: str = "stage",
        action: Any = None,
        raises: Exception | None = None,
        fail_times: int = 0,
        new_context: bool = False,
        replace_context: bool = False,
    ) -> None:
        self.name = name
        self.action = action
        self.raises = raises
        self.fail_times = fail_times
        self.new_context = new_context
        self.replace_context = replace_context
        self.calls = 0

    async def process(self, context: PipelineContext) -> PipelineContext:
        self.calls += 1
        if self.calls <= self.fail_times:
            raise RuntimeError(f"{self.name} failure #{self.calls}")
        if self.raises is not None:
            raise self.raises
        target = context
        if self.new_context:
            target = PipelineContext(query=context.query)
        elif self.replace_context:
            target = dataclasses.replace(context)
        if self.action is not None:
            self.action(target)
        return target


def _ctx() -> PipelineContext:
    return PipelineContext(query="test query")


def _status(ctx: PipelineContext, name: str) -> list[StageStatus]:
    return [m.status for m in ctx.stage_metrics if m.stage_name == name]


async def test_pipeline_logs_only_query_length_and_error_type(monkeypatch) -> None:
    from unittest.mock import MagicMock

    import quadkit.ai.rag.pipeline.executor as executor_module

    sentinel = "SENTINEL-sensitive-query-and-error"
    mock_logger = MagicMock()
    monkeypatch.setattr(executor_module, "logger", mock_logger)
    stage = _Stage("private-stage", raises=RuntimeError(sentinel))
    executor = PipelineExecutor(
        stages=[stage], default_error_strategy=ErrorStrategy.GRACEFUL
    )

    request_id_sentinel = "SENTINEL-private-request-id"
    context = PipelineContext(query=sentinel)
    context.request_id = request_id_sentinel
    await executor.execute(context)

    assert all(sentinel not in warning for warning in context.warnings)
    assert context.errors
    assert context.errors[0].error.error_type == "RuntimeError"
    assert sentinel not in str(context.errors[0].error)
    assert context.errors[0].error is not stage.raises
    assert sentinel not in str(mock_logger.mock_calls)
    assert request_id_sentinel not in str(mock_logger.mock_calls)
    assert any(
        call.kwargs.get("extra", {}).get("query_length") == len(sentinel)
        for call in mock_logger.info.call_args_list
    )
    assert any(
        call.kwargs.get("error_type") == "RuntimeError"
        for call in mock_logger.warning.call_args_list
    )


class TestErrorStrategies:
    async def test_fail_fast_raises_and_marks_failed(self) -> None:
        stage = _Stage("bad", raises=RuntimeError("boom"))
        executor = PipelineExecutor(
            stages=[stage], default_error_strategy=ErrorStrategy.FAIL_FAST
        )
        ctx = _ctx()
        with pytest.raises(PipelineExecutionError, match="RuntimeError") as raised:
            await executor.execute(ctx)
        assert raised.value.error_type == "RuntimeError"
        assert "boom" not in str(raised.value)
        assert stage.calls == 1
        assert "bad" in ctx.failed_stages
        assert ctx.errors[0].error.error_type == "RuntimeError"

    async def test_graceful_continues_after_failure(self) -> None:
        first = _Stage("bad", raises=RuntimeError("boom"))
        second = _Stage("good", action=lambda c: c.metadata.update({"reached": True}))
        executor = PipelineExecutor(
            stages=[first, second], default_error_strategy=ErrorStrategy.GRACEFUL
        )
        ctx = await executor.execute(_ctx())
        assert "bad" in ctx.failed_stages
        assert ctx.metadata["reached"] is True
        assert ctx.has_errors
        assert ctx.has_warnings
        assert second.calls == 1

    async def test_skip_marks_skipped_and_continues(self) -> None:
        first = _Stage("skipped", raises=RuntimeError("boom"))
        second = _Stage("good", action=lambda c: c.metadata.update({"reached": True}))
        executor = PipelineExecutor(
            stages=[first, second], default_error_strategy=ErrorStrategy.SKIP
        )
        ctx = await executor.execute(_ctx())
        assert _status(ctx, "skipped") == [StageStatus.SKIPPED]
        assert ctx.metadata["reached"] is True
        assert any("Skipped a pipeline stage" in w for w in ctx.warnings)
        assert all("skipped" not in w for w in ctx.warnings)

    async def test_retry_succeeds_after_failures(self) -> None:
        stage = _Stage("flaky", fail_times=2)
        executor = PipelineExecutor(
            stages=[stage],
            default_error_strategy=ErrorStrategy.RETRY,
            max_retries=3,
            retry_delay=0.001,
        )
        ctx = await executor.execute(_ctx())
        assert stage.calls == 3
        assert StageStatus.COMPLETED in _status(ctx, "flaky")

    async def test_retry_exhaustion_fails_stage(self) -> None:
        stage = _Stage("dead", raises=RuntimeError("always down"))
        executor = PipelineExecutor(
            stages=[stage],
            default_error_strategy=ErrorStrategy.RETRY,
            max_retries=2,
            retry_delay=0.001,
        )
        ctx = await executor.execute(_ctx())
        assert stage.calls == 3  # initial + 2 retries
        assert StageStatus.COMPLETED not in _status(ctx, "dead")
        assert ctx.has_errors

    async def test_fallback_strategy_degrades_gracefully(self) -> None:
        """FALLBACK is a declared strategy — it must degrade to the
        documented partial-results behaviour, not the 'unknown strategy'
        fallthrough."""
        first = _Stage("bad", raises=RuntimeError("boom"))
        second = _Stage("good", action=lambda c: c.metadata.update({"reached": True}))
        executor = PipelineExecutor(
            stages=[first, second], default_error_strategy=ErrorStrategy.FALLBACK
        )
        ctx = await executor.execute(_ctx())
        assert "bad" in ctx.failed_stages
        assert ctx.metadata["reached"] is True
        # The unhandled-strategy fallthrough marks its warning distinctly.
        assert not any("unhandled strategy" in w for w in ctx.warnings)

    async def test_new_context_success_not_reported_as_failure(self) -> None:
        """Regression: the success-path log used to index into
        stage_metrics and raise IndexError when a stage returned a new
        context — mis-reported as a stage failure."""
        marker: dict[str, Any] = {}

        def act(c: PipelineContext) -> None:
            c.metadata["marker"] = True

        stage = _Stage("flaky", fail_times=1, new_context=True, action=act)
        executor = PipelineExecutor(
            stages=[stage],
            default_error_strategy=ErrorStrategy.RETRY,
            max_retries=1,
            retry_delay=0.001,
        )
        result = await executor.execute(_ctx())
        # The stage's returned context becomes the pipeline context.
        assert result.metadata.get("marker") is True
        # No spurious IndexError error or 'unknown strategy' warning.
        assert not any(isinstance(e.error, IndexError) for e in result.errors)
        assert not any("Unknown error strategy" in w for w in result.warnings)
        assert stage.calls == 2


class TestParallelExecution:
    async def test_parallel_shared_context_merges(self) -> None:
        a = _Stage("a", action=lambda c: c.metadata.update({"from_a": 1}))
        b = _Stage("b", action=lambda c: c.metadata.update({"from_b": 2}))
        executor = PipelineExecutor(stages=[a, b])
        ctx = await executor.execute_parallel(_ctx())
        assert ctx.metadata["from_a"] == 1
        assert ctx.metadata["from_b"] == 2

    async def test_parallel_new_contexts_merge_all_results(self) -> None:
        """Regression: ``context = result`` let the last stage's context
        discard the other stages' work."""

        def act_a(c: PipelineContext) -> None:
            c.metadata["from_a"] = 1
            c.record_token_usage("embed_a", 10)

        def act_b(c: PipelineContext) -> None:
            c.metadata["from_b"] = 2
            c.record_token_usage("embed_b", 20)

        a = _Stage("a", action=act_a, new_context=True)
        b = _Stage("b", action=act_b, new_context=True)
        executor = PipelineExecutor(stages=[a, b])
        ctx = await executor.execute_parallel(_ctx())
        assert ctx.metadata["from_a"] == 1
        assert ctx.metadata["from_b"] == 2
        assert ctx.token_usage == {"embed_a": 10, "embed_b": 20}
        # No dangling RUNNING metric from the shared context.
        assert StageStatus.RUNNING not in [m.status for m in ctx.stage_metrics]

    async def test_parallel_replaced_context_no_duplication(self) -> None:
        """Identity-guard pin: a stage copying via dataclasses.replace
        shares list/dict objects — merging must not duplicate them."""

        def act(c: PipelineContext) -> None:
            c.metadata["key"] = "value"
            c.record_token_usage("op", 5)
            c.add_warning("shared warning")

        stage = _Stage("copy", action=act, replace_context=True)
        other = _Stage("other", action=lambda c: c.metadata.update({"o": 1}))
        executor = PipelineExecutor(stages=[stage, other])
        ctx = await executor.execute_parallel(_ctx())
        assert ctx.metadata["key"] == "value"
        assert ctx.metadata["o"] == 1
        assert ctx.token_usage == {"op": 5}
        assert ctx.warnings.count("shared warning") == 1
        # stage_metrics must not have been extended into itself.
        names = [m.stage_name for m in ctx.stage_metrics]
        assert names.count("copy") == 1
        assert names.count("other") == 1

    async def test_parallel_fail_fast_raises(self) -> None:
        """Regression: parallel used to swallow FAIL_FAST failures."""
        good = _Stage("good")
        bad = _Stage("bad", raises=RuntimeError("boom"))
        executor = PipelineExecutor(
            stages=[good, bad], default_error_strategy=ErrorStrategy.FAIL_FAST
        )
        with pytest.raises(PipelineExecutionError, match="RuntimeError") as raised:
            await executor.execute_parallel(_ctx())
        assert "boom" not in str(raised.value)
        assert raised.value.error_type == "RuntimeError"

    async def test_parallel_graceful_records_error_and_continues(self) -> None:
        good = _Stage("good", action=lambda c: c.metadata.update({"reached": True}))
        bad = _Stage("bad", raises=RuntimeError("boom"))
        executor = PipelineExecutor(
            stages=[good, bad], default_error_strategy=ErrorStrategy.GRACEFUL
        )
        ctx = await executor.execute_parallel(_ctx())
        assert ctx.metadata["reached"] is True
        assert ctx.has_errors
        assert "bad" in ctx.failed_stages

    def test_merge_context_same_object_is_noop(self) -> None:
        ctx = _ctx()
        ctx.record_token_usage("op", 3)
        result = PipelineExecutor._merge_context(ctx, ctx)
        assert result is ctx
        assert ctx.token_usage == {"op": 3}


class TestBuilderStrategyCoercion:
    def test_string_strategy_coerced_in_pipeline(self) -> None:
        from quadkit.ai.rag.config import PipelineConfig
        from quadkit.ai.rag.pipeline.builder import RAGPipeline

        config = PipelineConfig()
        config.default_error_strategy = "fail_fast"  # type: ignore[assignment]
        pipeline = RAGPipeline(config=config, stages=[])
        assert pipeline.executor.default_error_strategy is ErrorStrategy.FAIL_FAST

    def test_invalid_strategy_falls_back_to_graceful(self) -> None:
        from quadkit.ai.rag.config import PipelineConfig
        from quadkit.ai.rag.pipeline.builder import RAGPipeline

        config = PipelineConfig()
        config.default_error_strategy = 12345  # type: ignore[assignment]
        pipeline = RAGPipeline(config=config, stages=[])
        assert pipeline.executor.default_error_strategy is ErrorStrategy.GRACEFUL
