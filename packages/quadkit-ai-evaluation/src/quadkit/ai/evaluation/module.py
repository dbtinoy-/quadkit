"""Evaluation module for dependency injection."""

from __future__ import annotations

from typing import TYPE_CHECKING

from quadkit.contracts.ai.evaluation import (
    EvaluationHarnessProtocol,
    EvaluatorProtocol,
)
from quadkit.contracts.ai.experiment import (
    CheckpointStoreProtocol,
    ExperimentTrackerProtocol,
)
from quadkit.di.module import DynamicModule, Module, module

if TYPE_CHECKING:
    from quadkit.ai.evaluation.config import EvaluationConfig


@module
class EvaluationModule(Module):
    """Evaluation module for Quadkit applications.

    Provides evaluator and harness support for AI model evaluation.

    Usage::

        from quadkit.ai.evaluation import EvaluationModule
        from quadkit.ai.evaluation.config import EvaluationConfig

        @module(
            imports=[EvaluationModule.configure(EvaluationConfig(...))]
        )
        class AppModule(Module):
            pass
    """

    @classmethod
    def configure(cls, config: EvaluationConfig | None = None) -> DynamicModule:
        """Create an EvaluationModule with explicit configuration.

        Args:
            config: :class:`~quadkit.ai.evaluation.config.EvaluationConfig` or
                ``None`` for defaults.

        Returns:
            A :class:`~quadkit.di.module.DynamicModule` descriptor.
        """
        from quadkit.ai.evaluation.di.provider import EvaluationProvider

        return DynamicModule(
            module=cls,
            providers=[EvaluationProvider(config=config)],
            exports=[
                EvaluatorProtocol,
                EvaluationHarnessProtocol,
                ExperimentTrackerProtocol,
                CheckpointStoreProtocol,
            ],
        )

    @classmethod
    def stub(cls, config: EvaluationConfig | None = None) -> DynamicModule:
        """Create an EvaluationModule suitable for unit and integration testing.

        Uses in-memory or no-op evaluator implementations with minimal side
        effects.

        Args:
            config: Optional :class:`~quadkit.ai.evaluation.config.EvaluationConfig`
                override. Uses safe test defaults when ``None``.

        Returns:
            A :class:`~quadkit.di.module.DynamicModule` descriptor.
        """
        from quadkit.ai.evaluation.di.provider import EvaluationProvider

        return DynamicModule(
            module=cls,
            providers=[EvaluationProvider(config=config)],
            exports=[
                EvaluatorProtocol,
                EvaluationHarnessProtocol,
                ExperimentTrackerProtocol,
                CheckpointStoreProtocol,
            ],
        )


__all__ = ["EvaluationModule"]
