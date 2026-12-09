"""Evaluation harness for running evaluators on datasets.

Run semantics (the contract ``docs/SEMANTICS.md`` states in prose):

- **Order** is dataset order, or a ``seed``-shuffled order when a seed is
  set. Both are deterministic: the same dataset + seed always evaluates
  samples in the same sequence.
- **Cap**: ``max_samples`` keeps the first N samples of the run order.
- **Retry**: only evaluator *failures* retry — an ``Err`` result or a
  per-sample timeout. A low score is a legitimate result and never
  retries. Any other raise aborts the whole run.
- **Timeout**: ``timeout_seconds`` bounds each sample attempt; a timeout
  is an attempt failure and retries like any ``Err``.
- **Failure accounting**: exhausted samples score 0.0 with
  ``metrics={"error_type": ..., "attempts": N}`` and fixed-format
  feedback; no evaluator-controlled text enters the report.
"""

from __future__ import annotations

import asyncio
import random

from quadkit.ai.evaluation.exceptions import HarnessError
from quadkit.contracts.ai.evaluation import (
    EvaluationDataset,
    EvaluationHarnessProtocol,
    EvaluationResult,
    EvaluationSample,
    EvaluationScoreType,
    EvaluatorProtocol,
    RunReport,
)
from quadkit.logging import get_logger
from quadkit.result import Err, Ok, Result

logger = get_logger(__name__)


class EvaluationHarness(EvaluationHarnessProtocol):
    """Default evaluation harness implementation.

    Runs an evaluator against a dataset and produces a run report.
    Each sample gets 1 + max_retries attempts: evaluator ``Err``
    results and per-sample timeouts retry with no backoff (evaluator
    failures are fail-fast, not congestion), while low scores never
    retry and any other raise aborts the run.

    Args:
        pass_threshold: Minimum score for a sample to count as passed.
        max_samples: Evaluate at most the first N samples of the run
            order. ``None`` evaluates every sample.
        max_retries: Additional attempts per sample after an evaluator
            failure (``Err`` result or per-sample timeout). Low scores
            never retry.
        timeout_seconds: Per-sample-attempt timeout. ``None`` disables
            the timeout.
        seed: Shuffle the run order deterministically before applying
            the cap. ``None`` keeps dataset order.
        include_metadata: Attach run-shaping knobs and pass rate to
            ``report.metadata``. ``False`` yields an empty mapping.
    """

    def __init__(
        self,
        pass_threshold: float = 0.8,
        max_samples: int | None = None,
        max_retries: int = 3,
        timeout_seconds: float | None = 30,
        seed: int | None = None,
        include_metadata: bool = True,
    ) -> None:
        self._pass_threshold = pass_threshold
        self._max_samples = max_samples
        self._max_retries = max_retries
        self._timeout_seconds = timeout_seconds
        self._seed = seed
        self._include_metadata = include_metadata

    @property
    def name(self) -> str:
        return "evaluation_harness"

    def _run_order(self, samples: list[EvaluationSample]) -> list[EvaluationSample]:
        """Return the deterministic evaluation order for a run."""
        ordered = list(samples)
        if self._seed is not None:
            random.Random(self._seed).shuffle(ordered)
        if self._max_samples is not None:
            ordered = ordered[: self._max_samples]
        return ordered

    async def _evaluate_sample(
        self,
        evaluator: EvaluatorProtocol,
        sample: EvaluationSample,
    ) -> EvaluationResult:
        """Evaluate one sample with retry/timeout semantics.

        Raises:
            Exception: Any non-timeout raise from the evaluator aborts
                the run via the caller's boundary handler.
        """
        attempts = 0
        last_error_type = "UnknownError"
        while True:
            attempts += 1
            try:
                coro = evaluator.evaluate(
                    sample.input,
                    sample.output,
                    sample.reference,
                )
                if self._timeout_seconds is None:
                    result = await coro
                else:
                    result = await asyncio.wait_for(coro, self._timeout_seconds)
            except TimeoutError:
                # wait_for timeouts AND evaluator-raised TimeoutErrors both
                # land here: either way the attempt consumed its budget and
                # the sample may retry. Any other raise propagates and
                # aborts the run (see run()).
                last_error_type = "TimeoutError"
                result = None
            if result is not None and result.is_ok():
                return result.unwrap()
            if result is not None:
                last_error_type = type(result.unwrap_err()).__name__
            if attempts > self._max_retries:
                logger.warning(
                    "sample_evaluation_failed",
                    error_type=last_error_type,
                    attempts=attempts,
                )
                return EvaluationResult(
                    score=0.0,
                    score_type=EvaluationScoreType.CUSTOM,
                    feedback=f"Evaluation failed ({last_error_type})",
                    metrics={"error_type": last_error_type, "attempts": attempts},
                )

    async def run(
        self,
        dataset: EvaluationDataset,
        evaluator: EvaluatorProtocol,
    ) -> Result[RunReport, Exception]:
        results: list[EvaluationResult] = []
        passed = 0
        ordered = self._run_order(dataset.samples)

        logger.info(
            "evaluation_run_started",
            dataset=dataset.name,
            samples=len(ordered),
            evaluator=evaluator.name,
        )

        try:
            for sample in ordered:
                eval_result = await self._evaluate_sample(evaluator, sample)
                results.append(eval_result)
                if eval_result.score >= self._pass_threshold:
                    passed += 1

            total = len(results)
            average = sum(r.score for r in results) / total if total > 0 else 0.0

            metadata: dict[str, object] = {}
            if self._include_metadata:
                metadata = {
                    "pass_threshold": self._pass_threshold,
                    "pass_rate": passed / total if total > 0 else 0.0,
                }
                if self._seed is not None:
                    metadata["seed"] = self._seed
                if self._max_samples is not None:
                    metadata["max_samples"] = self._max_samples
                    metadata["capped_from"] = len(dataset.samples)

            report = RunReport(
                dataset_name=dataset.name,
                evaluator_name=evaluator.name,
                total_samples=total,
                passed_samples=passed,
                average_score=average,
                results=results,
                metadata=metadata,
            )

            logger.info(
                "evaluation_run_completed",
                dataset=dataset.name,
                total=total,
                passed=passed,
                average_score=average,
            )
            return Ok(report)
        except Exception as e:  # noqa: BLE001 — exception boundary: log error_type, then map to a typed error
            error_type = type(e).__name__
            logger.error(
                "evaluation_run_failed",
                dataset=dataset.name,
                error_type=error_type,
            )
            return Err(
                HarnessError(
                    "Evaluation run failed",
                    details={"error_type": error_type},
                )
            )


__all__ = ["EvaluationHarness"]
