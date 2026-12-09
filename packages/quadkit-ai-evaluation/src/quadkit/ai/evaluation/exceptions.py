"""Exceptions for the AI Evaluation subsystem."""

from __future__ import annotations

from quadkit.contracts.ai.exceptions import EvaluationError as BaseEvaluationError


class EvaluationConfigError(BaseEvaluationError):
    """Raised when evaluation configuration is invalid."""

    _code = "QK_ERR_EVAL_002"


class EvaluatorNotFoundError(BaseEvaluationError):
    """Raised when a requested evaluator cannot be found."""

    _code = "QK_ERR_EVAL_003"


class DatasetError(BaseEvaluationError):
    """Raised when there's an error with the evaluation dataset."""

    _code = "QK_ERR_EVAL_004"


class HarnessError(BaseEvaluationError):
    """Raised when the evaluation harness encounters an error."""

    _code = "QK_ERR_EVAL_005"


class TrackingError(BaseEvaluationError):
    """Raised when experiment tracking cannot persist or read run state."""

    _code = "QK_ERR_EVAL_006"


class CheckpointError(BaseEvaluationError):
    """Raised when a checkpoint is missing or fails digest verification."""

    _code = "QK_ERR_EVAL_007"


class AblationError(BaseEvaluationError):
    """Raised when an ablation references unknown checkpoints."""

    _code = "QK_ERR_EVAL_008"


class AnalysisError(BaseEvaluationError):
    """Raised when a run analysis cannot be produced."""

    _code = "QK_ERR_EVAL_009"


__all__ = [
    "AblationError",
    "AnalysisError",
    "CheckpointError",
    "DatasetError",
    "EvaluationConfigError",
    "EvaluatorNotFoundError",
    "HarnessError",
    "TrackingError",
]
