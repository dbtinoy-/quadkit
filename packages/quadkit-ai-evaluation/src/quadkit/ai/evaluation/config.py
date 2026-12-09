"""Evaluation configuration for the Quadkit framework."""

from __future__ import annotations

from typing import ClassVar, cast

from quadkit.ai.evaluation import constants as const
from quadkit.config.base import BaseConfig
from quadkit.contracts.core.config import Environment
from quadkit.validation import ConfigDict, Field

ENV_PREFIX: str = const.ENV_PREFIX
ENV_NESTED_DELIMITER: str = const.ENV_NESTED_DELIMITER


class EvaluationConfig(BaseConfig):
    """Configuration for the evaluation subsystem.

    Attributes:
        enabled: Enable the AI evaluation subsystem.
        default_threshold: Default score threshold for passing evaluations.
        include_metadata: Whether to include metadata in run reports.
        max_samples: Maximum number of samples per evaluation run.
        max_retries: Maximum retries for failed evaluations.
        timeout_seconds: Timeout for evaluation execution in seconds.

    Note:
        Embedding model selection belongs to the injected embedding
        client (see ``EmbeddingDistanceEvaluator.set_embedding_client``);
        there is intentionally no model knob here.


    Example::

        config = EvaluationConfig(
            default_threshold=0.9,
            max_samples=100,
        )
    """

    config_section: ClassVar[str] = "ai_evaluation"

    model_config: ClassVar[ConfigDict] = cast(
        "ConfigDict",
        {
            "env_prefix": ENV_PREFIX,
            "env_nested_delimiter": ENV_NESTED_DELIMITER,
            "extra": "ignore",
        },
    )

    enabled: bool = Field(
        default=True, description="Enable the AI evaluation subsystem"
    )
    name: str = "ai_evaluation"
    env: Environment | None = Field(None, description="Deployment environment")

    experiment_dir: str | None = Field(
        default=None,
        description="Base directory for experiment tracking and checkpoint artifacts",
    )

    default_seed: int | None = Field(
        default=None,
        ge=0,
        description="Default seed for reproducible experiment runs",
    )

    default_threshold: float = Field(
        default=0.8,
        ge=0.0,
        le=1.0,
        description="Default score threshold for passing evaluations",
    )

    include_metadata: bool = Field(
        default=True,
        description="Whether to include metadata in run reports",
    )

    max_samples: int | None = Field(
        default=None,
        ge=1,
        description="Maximum number of samples per evaluation run",
    )

    max_retries: int = Field(
        default=3,
        ge=0,
        description="Maximum retries for failed evaluations",
    )

    timeout_seconds: int = Field(
        default=30,
        ge=1,
        description="Timeout for evaluation execution in seconds",
    )


__all__ = ["ENV_NESTED_DELIMITER", "ENV_PREFIX", "EvaluationConfig"]
