"""Tests for the experiment tracking module."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from quadkit.ai.evaluation.exceptions import TrackingError
from quadkit.ai.evaluation.tracking import LocalTracker, make_run_id
from quadkit.contracts.ai.experiment import (
    ExperimentConfig,
    RunStatus,
)


class TestMakeRunId:
    def test_identical_config_produces_identical_id(self) -> None:
        config: dict[str, object] = {"model": "gpt-4o", "max_tokens": 128}
        assert make_run_id("probe", 42, config) == make_run_id("probe", 42, config)

    def test_seed_changes_id(self) -> None:
        config: dict[str, object] = {"model": "gpt-4o"}
        assert make_run_id("probe", 42, config) != make_run_id("probe", 43, config)

    def test_key_order_is_insensitive(self) -> None:
        first = make_run_id("probe", 42, {"a": 1, "b": 2})
        second = make_run_id("probe", 42, {"b": 2, "a": 1})
        assert first == second


class TestLocalTracker:
    @pytest.fixture
    def tracker(self, tmp_path) -> LocalTracker:
        return LocalTracker(root=tmp_path)

    async def test_start_creates_seed_stable_run(self, tracker: LocalTracker) -> None:
        config = ExperimentConfig(name="probe", seed=42, config={"model": "gpt-4o"})
        run = await tracker.start(config)
        assert run.run_id.startswith("probe-42-")
        assert run.status == RunStatus.RUNNING
        resumed = await tracker.start(
            ExperimentConfig(name="probe", seed=42, config={"model": "gpt-4o"})
        )
        assert resumed.run_id == run.run_id

    async def test_different_seed_creates_distinct_run(
        self, tracker: LocalTracker
    ) -> None:
        first = await tracker.start(
            ExperimentConfig(name="probe", seed=42, config={"model": "gpt-4o"})
        )
        second = await tracker.start(
            ExperimentConfig(name="probe", seed=43, config={"model": "gpt-4o"})
        )
        assert first.run_id != second.run_id

    async def test_log_metric_and_snapshot(
        self,
        tracker: LocalTracker,
    ) -> None:
        run = await tracker.start(ExperimentConfig(name="probe", seed=42, config={}))
        await tracker.log_metric(run.run_id, "tokens", 100.0, step=0)
        await tracker.log_metric(run.run_id, "tokens", 150.0, step=1)
        await tracker.log_metric(run.run_id, "score", 0.9, step=1)
        snapshot = await tracker.snapshot(run.run_id)
        assert snapshot["metrics"]["tokens"] == 150.0
        assert snapshot["metrics"]["score"] == 0.9

    async def test_log_error_and_snapshot_counts(
        self,
        tracker: LocalTracker,
    ) -> None:
        run = await tracker.start(ExperimentConfig(name="probe", seed=42, config={}))
        await tracker.log_error(run.run_id, "LLM_RATE_LIMITED", "503", step=0)
        await tracker.log_error(run.run_id, "LLM_RATE_LIMITED", "429", step=1)
        await tracker.log_error(run.run_id, "TIMEOUT", "slow", step=1)
        snapshot = await tracker.snapshot(run.run_id)
        assert snapshot["error_kinds"] == {"LLM_RATE_LIMITED": 2, "TIMEOUT": 1}

    async def test_resume_and_finish(self, tracker: LocalTracker) -> None:
        run = await tracker.start(ExperimentConfig(name="probe", seed=42, config={}))
        await tracker.finish(run.run_id, status=RunStatus.COMPLETED)
        resumed = await tracker.resume(run.run_id)
        assert resumed is not None
        assert resumed.status == RunStatus.COMPLETED
        assert resumed.finished_at is not None

    async def test_resume_unknown_returns_none(self, tracker: LocalTracker) -> None:
        assert await tracker.resume("nope-1-abcdef12") is None

    async def test_snapshot_unknown_raises(self, tracker: LocalTracker) -> None:
        with pytest.raises(TrackingError, match="unknown run"):
            await tracker.snapshot("nope-1-abcdef12")

    async def test_run_id_cannot_escape_storage_root(self, tracker: LocalTracker) -> None:
        with pytest.raises(ValueError, match="Invalid evaluation storage identifier"):
            await tracker.resume("../outside")

        assert not (tracker._root / "outside").exists()

    async def test_read_error_hides_run_id_path_and_exception_text(
        self, tracker: LocalTracker
    ) -> None:
        run = await tracker.start(
            ExperimentConfig(name="private-experiment", seed=42, config={})
        )
        private_detail = "permission denied /srv/private/tenant-42/run.json"

        with patch.object(Path, "read_text", side_effect=OSError(private_detail)):
            with pytest.raises(TrackingError) as exc_info:
                await tracker.resume(run.run_id)

        assert run.run_id not in str(exc_info.value)
        assert private_detail not in str(exc_info.value)
        assert "/srv/private/tenant-42/run.json" not in str(exc_info.value)
        assert "OSError" in str(exc_info.value)
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__suppress_context__ is True

    def test_make_run_id_rejects_path_separators(self) -> None:
        with pytest.raises(ValueError, match="Invalid evaluation storage identifier"):
            make_run_id("../private", 42, {})
