"""DI Provider for the AI Evaluation subsystem."""

from __future__ import annotations

from typing import TYPE_CHECKING

from quadkit.ai.evaluation.config import EvaluationConfig
from quadkit.contracts.ai.evaluation import EvaluatorProtocol
from quadkit.contracts.ai.experiment import (
    CheckpointStoreProtocol,
    ExperimentTrackerProtocol,
)
from quadkit.contracts.core.health import HealthCheckResult, HealthStatus
from quadkit.di.provider import Provider, ProviderPriority
from quadkit.logging import get_logger

if TYPE_CHECKING:
    from quadkit.contracts.core.di import (
        BootContainerProtocol,
        ContainerRegistrarProtocol,
    )

logger = get_logger(__name__)


class EvaluationProvider(Provider):
    """Registers evaluation services with the DI container."""

    name = "evaluation"
    priority = ProviderPriority.DOMAIN
    config_key: str | None = "ai_evaluation"
    config_model: type | None = EvaluationConfig

    def __init__(self, config: EvaluationConfig | None = None) -> None:
        super().__init__()
        self._requested_config = config
        self._config = config or EvaluationConfig()

    async def register(self, container: ContainerRegistrarProtocol) -> None:
        self._config = self._requested_config or self._config or EvaluationConfig()
        container.singleton(EvaluationConfig, instance=self._config)

        from quadkit.ai.evaluation.evaluators.criteria import CriteriaEvaluator
        from quadkit.ai.evaluation.evaluators.embedding_distance import (
            EmbeddingDistanceEvaluator,
        )
        from quadkit.ai.evaluation.evaluators.qa import QAEvaluator
        from quadkit.ai.evaluation.evaluators.string_distance import (
            StringDistanceEvaluator,
        )
        from quadkit.ai.evaluation.harness.runner import EvaluationHarness

        container.singleton(
            EvaluatorProtocol,
            CriteriaEvaluator(),
            name="criteria",
        )
        container.singleton(
            EvaluatorProtocol,
            QAEvaluator(),
            name="qa",
        )
        container.singleton(
            EvaluatorProtocol,
            StringDistanceEvaluator(),
            name="string_distance",
        )
        container.singleton(
            EvaluatorProtocol,
            EmbeddingDistanceEvaluator(),
            name="embedding_distance",
        )
        container.singleton(
            EvaluationHarness,
            EvaluationHarness(
                pass_threshold=self._config.default_threshold,
                max_samples=self._config.max_samples,
                max_retries=self._config.max_retries,
                timeout_seconds=self._config.timeout_seconds,
                seed=self._config.default_seed,
                include_metadata=self._config.include_metadata,
            ),
        )

        from quadkit.ai.evaluation.checkpoints import FileCheckpointStore
        from quadkit.ai.evaluation.tracking import LocalTracker

        experiment_root = self._config.experiment_dir or "runs"
        container.singleton(
            ExperimentTrackerProtocol,
            LocalTracker(root=experiment_root),
        )
        container.singleton(
            CheckpointStoreProtocol,
            FileCheckpointStore(root=experiment_root),
        )

        logger.info("evaluation_provider_registered")

    async def boot(self, container: BootContainerProtocol) -> None:
        logger.info("evaluation_provider_booted")

    async def shutdown(self) -> None:
        """Shutdown phase — no cleanup required for the local tracker."""
        logger.debug("evaluation_shutdown")

    async def health_check(self, timeout: float = 5.0) -> HealthCheckResult:
        return HealthCheckResult(
            component="evaluation",
            status=HealthStatus.HEALTHY,
            details={"status": "ok"},
        )


__all__ = ["EvaluationProvider"]
