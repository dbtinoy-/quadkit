"""Run-semantics contract: order, cap, retry, timeout, seed, metadata.

Pins the harness behaviors ``docs/SEMANTICS.md`` promises: deterministic
dataset/seeded order, first-N capping, retry of failures only (never of
low scores), per-sample timeouts as retryable attempt failures, aborts on
non-timeout raises, and config-to-harness wiring through the provider.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.ai.evaluation.config import EvaluationConfig
from quadkit.ai.evaluation.di.provider import EvaluationProvider
from quadkit.ai.evaluation.harness.runner import EvaluationHarness
from quadkit.contracts.ai.evaluation import (
    EvaluationDataset,
    EvaluationResult,
    EvaluationSample,
    EvaluationScoreType,
    RunReport,
)
from quadkit.result import Err, Ok


def _sample(i: int) -> EvaluationSample:
    return EvaluationSample(id=f"s{i}", input=f"q{i}", reference=f"a{i}", metadata={})


def _dataset(n: int, name: str = "sem") -> EvaluationDataset:
    return EvaluationDataset(
        name=name, samples=[_sample(i) for i in range(n)], metadata={}
    )


def _ok(score: float = 1.0) -> Any:
    return Ok(
        EvaluationResult(
            score=score,
            score_type=EvaluationScoreType.EXACT_MATCH,
            feedback="ok",
            metrics={},
        )
    )


def _evaluator(results: Any) -> MagicMock:
    evaluator = MagicMock()
    evaluator.name = "sem-eval"
    if isinstance(results, list):
        evaluator.evaluate = AsyncMock(side_effect=results)
    else:
        evaluator.evaluate = AsyncMock(return_value=results)
    return evaluator


def _seen_ids(evaluator: MagicMock) -> list[str]:
    return [call.args[0] for call in evaluator.evaluate.call_args_list]


class TestRunOrderAndCap:
    async def test_default_order_is_dataset_order(self) -> None:
        evaluator = _evaluator(_ok())
        report = (await EvaluationHarness().run(_dataset(5), evaluator)).unwrap()

        assert _seen_ids(evaluator) == [f"q{i}" for i in range(5)]
        assert report.total_samples == 5

    async def test_max_samples_keeps_first_n(self) -> None:
        evaluator = _evaluator(_ok())
        harness = EvaluationHarness(max_samples=2)
        report = (await harness.run(_dataset(5), evaluator)).unwrap()

        assert _seen_ids(evaluator) == ["q0", "q1"]
        assert report.total_samples == 2
        assert report.metadata["capped_from"] == 5
        assert report.metadata["max_samples"] == 2

    async def test_same_seed_reproduces_order(self) -> None:
        first_eval, second_eval = _evaluator(_ok()), _evaluator(_ok())
        first = (
            await EvaluationHarness(seed=7).run(_dataset(10), first_eval)
        ).unwrap()
        second = (
            await EvaluationHarness(seed=7).run(_dataset(10), second_eval)
        ).unwrap()

        assert _seen_ids(first_eval) == _seen_ids(second_eval)
        assert [r.score for r in first.results] == [r.score for r in second.results]
        assert first.metadata["seed"] == 7

    async def test_seed_shuffles_away_from_dataset_order(self) -> None:
        evaluator = _evaluator(_ok())
        await EvaluationHarness(seed=7).run(_dataset(10), evaluator)

        assert _seen_ids(evaluator) != [f"q{i}" for i in range(10)]

    async def test_cap_applies_after_shuffle(self) -> None:
        evaluator = _evaluator(_ok())
        harness = EvaluationHarness(seed=7, max_samples=3)
        report = (await harness.run(_dataset(10), evaluator)).unwrap()

        assert report.total_samples == 3
        assert report.metadata["capped_from"] == 10
        # Same seed+cap twice selects the same samples.
        again = _evaluator(_ok())
        await EvaluationHarness(seed=7, max_samples=3).run(_dataset(10), again)
        assert _seen_ids(again) == _seen_ids(evaluator)


class TestRetrySemantics:
    async def test_flaky_evaluator_recovers(self) -> None:
        evaluator = _evaluator([Err(ValueError("boom")), Err(ValueError("boom")), _ok(0.9)])
        report = (
            await EvaluationHarness(max_retries=3).run(_dataset(1), evaluator)
        ).unwrap()

        assert report.results[0].score == 0.9
        assert evaluator.evaluate.call_count == 3

    async def test_exhausted_sample_scores_zero_with_attempts(self) -> None:
        evaluator = _evaluator(Err(ValueError("nope")))
        report = (
            await EvaluationHarness(max_retries=2).run(_dataset(1), evaluator)
        ).unwrap()

        result = report.results[0]
        assert result.score == 0.0
        assert result.metrics == {"error_type": "ValueError", "attempts": 3}
        assert evaluator.evaluate.call_count == 3
        assert report.passed_samples == 0

    async def test_low_score_never_retries(self) -> None:
        evaluator = _evaluator(_ok(0.1))
        report = (
            await EvaluationHarness(max_retries=3).run(_dataset(1), evaluator)
        ).unwrap()

        assert report.results[0].score == 0.1
        assert evaluator.evaluate.call_count == 1
        assert report.passed_samples == 0

    async def test_zero_retries_means_single_attempt(self) -> None:
        evaluator = _evaluator(Err(ValueError("nope")))
        report = (
            await EvaluationHarness(max_retries=0).run(_dataset(1), evaluator)
        ).unwrap()

        assert report.results[0].metrics["attempts"] == 1
        assert evaluator.evaluate.call_count == 1

    async def test_non_timeout_raise_aborts_run(self) -> None:
        evaluator = _evaluator(Err(ValueError("unreached")))
        evaluator.evaluate = AsyncMock(side_effect=KeyError("bug"))
        result = await EvaluationHarness(max_retries=3).run(_dataset(3), evaluator)

        assert result.is_err()
        assert result.unwrap_err().details == {"error_type": "KeyError"}
        assert evaluator.evaluate.call_count == 1


class TestTimeoutSemantics:
    async def test_slow_sample_times_out_then_scores_zero(self) -> None:
        async def _slow(*args: Any, **kwargs: Any) -> Any:
            await asyncio.sleep(5)
            return _ok()

        evaluator = MagicMock()
        evaluator.name = "slow"
        evaluator.evaluate = AsyncMock(side_effect=_slow)
        harness = EvaluationHarness(max_retries=1, timeout_seconds=0.01)
        report = (await harness.run(_dataset(1), evaluator)).unwrap()

        result = report.results[0]
        assert result.score == 0.0
        assert result.metrics == {"error_type": "TimeoutError", "attempts": 2}
        assert evaluator.evaluate.call_count == 2

    async def test_timeout_retry_can_recover(self) -> None:
        calls = 0

        async def _flaky(*args: Any, **kwargs: Any) -> Any:
            nonlocal calls
            calls += 1
            if calls == 1:
                await asyncio.sleep(5)
            return _ok(0.8)

        evaluator = MagicMock()
        evaluator.name = "flaky"
        evaluator.evaluate = AsyncMock(side_effect=_flaky)
        harness = EvaluationHarness(max_retries=1, timeout_seconds=0.05)
        report = (await harness.run(_dataset(1), evaluator)).unwrap()

        assert report.results[0].score == 0.8
        assert calls == 2

    async def test_no_timeout_when_disabled(self) -> None:
        evaluator = _evaluator(_ok())
        harness = EvaluationHarness(timeout_seconds=None)
        report = (await harness.run(_dataset(2), evaluator)).unwrap()

        assert report.total_samples == 2


class TestThresholdAndMetadata:
    async def test_threshold_from_constructor(self) -> None:
        evaluator = _evaluator(_ok(0.5))
        report = (
            await EvaluationHarness(pass_threshold=0.4).run(_dataset(2), evaluator)
        ).unwrap()

        assert report.passed_samples == 2
        assert report.metadata["pass_threshold"] == 0.4
        assert report.metadata["pass_rate"] == 1.0

    async def test_include_metadata_false_yields_empty_mapping(self) -> None:
        evaluator = _evaluator(_ok())
        report = (
            await EvaluationHarness(include_metadata=False).run(_dataset(2), evaluator)
        ).unwrap()

        assert report.metadata == {}

    async def test_metadata_omits_inactive_knobs(self) -> None:
        evaluator = _evaluator(_ok())
        report = (await EvaluationHarness().run(_dataset(2), evaluator)).unwrap()

        assert "seed" not in report.metadata
        assert "max_samples" not in report.metadata
        assert "capped_from" not in report.metadata


class TestProviderWiring:
    async def test_config_knobs_reach_harness(self) -> None:
        config = EvaluationConfig(
            default_threshold=0.4,
            max_samples=7,
            max_retries=1,
            timeout_seconds=5,
            default_seed=11,
            include_metadata=False,
        )
        container = MagicMock()
        registered: dict[str, Any] = {}
        container.singleton = lambda key, instance=None, **kw: registered.setdefault(
            getattr(key, "__name__", key), instance
        )

        await EvaluationProvider(config=config).register(container)

        harness = registered["EvaluationHarness"]
        assert harness._pass_threshold == 0.4
        assert harness._max_samples == 7
        assert harness._max_retries == 1
        assert harness._timeout_seconds == 5
        assert harness._seed == 11
        assert harness._include_metadata is False

    async def test_wired_harness_honours_threshold(self) -> None:
        from quadkit.di.container.container import Container

        config = EvaluationConfig(default_threshold=0.9)
        container = Container()
        await EvaluationProvider(config=config).register(container)
        harness = await container.resolve(EvaluationHarness)

        report = (await harness.run(_dataset(1), _evaluator(_ok(0.5)))).unwrap()

        assert isinstance(report, RunReport)
        assert report.passed_samples == 0
