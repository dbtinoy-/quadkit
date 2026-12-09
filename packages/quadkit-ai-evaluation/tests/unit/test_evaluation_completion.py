"""Completion pins for the thin ai-evaluation package (round 75).

Covers the completed gaps:
- EvaluationSample carries the pre-computed output being evaluated
  (offline datasets) and the harness passes it through
- tracker log_metric/log_error reject unknown runs instead of creating
  orphan run directories
- finish() logs the finished_at timestamp, not the run object
- the family-standard events module exists and is exported
"""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from quadkit.ai.evaluation import (
    EvaluationRunCompletedEvent,
    EvaluationRunStartedEvent,
)
from quadkit.ai.evaluation.exceptions import TrackingError
from quadkit.ai.evaluation.tracking import LocalTracker
from quadkit.contracts.ai.evaluation import (
    EvaluationDataset,
    EvaluationResult,
    EvaluationSample,
)
from quadkit.contracts.ai.experiment import ExperimentConfig
from quadkit.contracts.domain.events import DomainEvent
from quadkit.result import Ok

# ---------------------------------------------------------------------------
# EvaluationSample.output — offline evaluation output
# ---------------------------------------------------------------------------


def test_sample_carries_output() -> None:
    sample = EvaluationSample(
        id="s1",
        input="q",
        reference="r",
        metadata={},
        output="pre-computed answer",
    )
    assert sample.output == "pre-computed answer"


def test_sample_output_defaults_empty() -> None:
    """Backward compatible: reference-only datasets omit the output."""
    sample = EvaluationSample(id="s1", input="q", reference="r", metadata={})
    assert sample.output == ""


# ---------------------------------------------------------------------------
# Harness passes sample.output to the evaluator
# ---------------------------------------------------------------------------


class _CapturingEvaluator:
    """Evaluator that records the exact (input, output, reference) args."""

    name = "capturing"

    def __init__(self, score: float = 0.9) -> None:
        self.calls: list[tuple[str, str, str]] = []
        self._score = score

    async def evaluate(
        self, input: str, output: str, reference: str
    ) -> Ok[EvaluationResult, Exception]:
        self.calls.append((input, output, reference))
        return Ok(
            EvaluationResult(
                score=self._score,
                score_type=_score_type(),
                feedback="ok",
                metrics={},
            )
        )


def _score_type() -> Any:
    from quadkit.contracts.ai.evaluation import EvaluationScoreType

    return EvaluationScoreType.EXACT_MATCH


class TestHarnessOutputPassThrough:
    @pytest.mark.asyncio
    async def test_sample_output_reaches_evaluator(self) -> None:
        from quadkit.ai.evaluation.harness.runner import EvaluationHarness

        evaluator = _CapturingEvaluator()
        dataset = EvaluationDataset(
            name="offline",
            samples=[
                EvaluationSample(
                    id="s1",
                    input="what is X?",
                    reference="42",
                    metadata={},
                    output="the answer is 42",
                )
            ],
            metadata={},
        )

        result = await EvaluationHarness().run(dataset, evaluator)

        assert result.is_ok()
        assert evaluator.calls == [("what is X?", "the answer is 42", "42")]

    @pytest.mark.asyncio
    async def test_sample_without_output_passes_empty(self) -> None:
        from quadkit.ai.evaluation.harness.runner import EvaluationHarness

        evaluator = _CapturingEvaluator()
        dataset = EvaluationDataset(
            name="ref-only",
            samples=[EvaluationSample(id="s1", input="q", reference="r", metadata={})],
            metadata={},
        )

        await EvaluationHarness().run(dataset, evaluator)

        assert evaluator.calls == [("q", "", "r")]


# ---------------------------------------------------------------------------
# Tracker rejects unknown runs in log_metric/log_error
# ---------------------------------------------------------------------------


class TestTrackerUnknownRun:
    @pytest.mark.asyncio
    async def test_log_metric_unknown_run_raises(self, tmp_path: Path) -> None:
        tracker = LocalTracker(root=tmp_path)

        with pytest.raises(TrackingError, match="unknown run"):
            await tracker.log_metric("nope", "score", 1.0)

        # no orphan run directory may be created
        assert not (tmp_path / "runs" / "nope").exists()

    @pytest.mark.asyncio
    async def test_log_error_unknown_run_raises(self, tmp_path: Path) -> None:
        tracker = LocalTracker(root=tmp_path)

        with pytest.raises(TrackingError, match="unknown run"):
            await tracker.log_error("nope", "boom", "it broke")

        assert not (tmp_path / "runs" / "nope").exists()

    @pytest.mark.asyncio
    async def test_log_metric_known_run_still_works(self, tmp_path: Path) -> None:
        tracker = LocalTracker(root=tmp_path)
        run = await tracker.start(
            ExperimentConfig(name="exp", seed=1, config={"k": "v"})
        )

        await tracker.log_metric(run.run_id, "score", 0.9)
        metrics = await tracker.metrics(run.run_id)
        assert metrics[0].name == "score"
        assert metrics[0].value == 0.9


# ---------------------------------------------------------------------------
# finish() logs the timestamp, not the run object
# ---------------------------------------------------------------------------


class TestFinishLogging:
    @pytest.mark.asyncio
    async def test_finish_logs_finished_at(self, tmp_path: Path) -> None:
        import quadkit.ai.evaluation.tracking as tracking_mod

        tracker = LocalTracker(root=tmp_path)
        run = await tracker.start(ExperimentConfig(name="exp", seed=2, config={}))

        fake = MagicMock()
        original = tracking_mod.logger
        tracking_mod.logger = fake  # type: ignore[assignment]
        try:
            await tracker.finish(run.run_id)
        finally:
            tracking_mod.logger = original

        info_calls = [
            c for c in fake.info.call_args_list if "finished_at" in (c.kwargs or {})
        ]
        assert info_calls, "finish must log finished_at"
        finished_at = info_calls[0].kwargs["finished_at"]
        assert isinstance(finished_at, str)
        assert finished_at
        # and the raw run object must not be logged
        assert not any(
            dataclasses.is_dataclass(v) and v.__class__.__name__ == "ExperimentRun"
            for c in fake.info.call_args_list
            for v in (c.args or ()) + tuple((c.kwargs or {}).values())
        )


# ---------------------------------------------------------------------------
# Family-standard events module
# ---------------------------------------------------------------------------


class TestEventsModule:
    def test_events_are_domain_events(self) -> None:
        started = EvaluationRunStartedEvent(run_id="r1", experiment="exp", seed=7)
        completed = EvaluationRunCompletedEvent(run_id="r1", status="completed")

        assert isinstance(started, DomainEvent)
        assert isinstance(completed, DomainEvent)
        assert started.run_id == "r1"
        assert started.seed == 7
        assert completed.status == "completed"
        # base fields are auto-populated
        assert started.event_id is not None
        assert started.occurred_at is not None
