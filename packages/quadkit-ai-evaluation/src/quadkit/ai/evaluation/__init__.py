"""AI Evaluation framework for Quadkit.

Provides evaluators, a harness, and reproducible experiment tracking:
seed-stable run ids, metric/error streams, digest-verified checkpoints,
ablation comparisons, and error analysis for completed runs.
"""

from __future__ import annotations

from quadkit.ai.evaluation.ablation import AblationRunner
from quadkit.ai.evaluation.analysis import ErrorAnalysis
from quadkit.ai.evaluation.checkpoints import FileCheckpointStore
from quadkit.ai.evaluation.config import EvaluationConfig
from quadkit.ai.evaluation.constants import (
    DEFAULT_THRESHOLD,
    DEFAULT_TIMEOUT_SECONDS,
    MAX_RETRIES,
)
from quadkit.ai.evaluation.di.provider import EvaluationProvider
from quadkit.ai.evaluation.events import (
    EvaluationRunCompletedEvent,
    EvaluationRunStartedEvent,
)
from quadkit.ai.evaluation.exceptions import (
    AblationError,
    AnalysisError,
    CheckpointError,
    DatasetError,
    EvaluationConfigError,
    EvaluatorNotFoundError,
    HarnessError,
    TrackingError,
)
from quadkit.ai.evaluation.module import EvaluationModule
from quadkit.ai.evaluation.tracking import LocalTracker, make_run_id
from quadkit.ai.evaluation.types import (
    BatchEvaluationResult,
    EvaluationDataset,
    EvaluationResult,
    EvaluationRunContext,
    EvaluationSample,
    RunReport,
)
from quadkit.contracts.ai.experiment import (
    AblationResult,
    AnalysisReport,
    Checkpoint,
    CheckpointStoreProtocol,
    ErrorRecord,
    ExperimentConfig,
    ExperimentRun,
    ExperimentTrackerProtocol,
    MetricRecord,
    RunStatus,
)

__all__ = [
    "DEFAULT_THRESHOLD",
    "DEFAULT_TIMEOUT_SECONDS",
    "MAX_RETRIES",
    "AblationError",
    "AblationResult",
    "AblationRunner",
    "AnalysisError",
    "AnalysisReport",
    "BatchEvaluationResult",
    "Checkpoint",
    "CheckpointError",
    "CheckpointStoreProtocol",
    "DatasetError",
    "ErrorAnalysis",
    "ErrorRecord",
    "EvaluationConfig",
    "EvaluationConfigError",
    "EvaluationDataset",
    "EvaluationModule",
    "EvaluationProvider",
    "EvaluationResult",
    "EvaluationRunCompletedEvent",
    "EvaluationRunContext",
    "EvaluationRunStartedEvent",
    "EvaluationSample",
    "EvaluatorNotFoundError",
    "ExperimentConfig",
    "ExperimentRun",
    "ExperimentTrackerProtocol",
    "FileCheckpointStore",
    "HarnessError",
    "LocalTracker",
    "MetricRecord",
    "RunReport",
    "RunStatus",
    "TrackingError",
    "make_run_id",
]
