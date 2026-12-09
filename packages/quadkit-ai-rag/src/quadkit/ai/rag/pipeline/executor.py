"""Pipeline executor for orchestrating stage execution."""

from __future__ import annotations

# to annotate failures and continue per configured error strategies rather than crash the runner
import asyncio

from quadkit.ai.rag.pipeline.base import PipelineStageProtocol
from quadkit.ai.rag.pipeline.types import (
    ErrorStrategy,
    PipelineContext,
    PipelineExecutionError,
    StageStatus,
)
from quadkit.logging import get_logger, safe_error_type

logger = get_logger(__name__)


class PipelineExecutor:
    """Executes pipeline stages in sequence with error handling.

    The executor orchestrates the execution of pipeline stages,
    handling errors according to configured strategies and
    tracking metrics throughout execution.
    """

    def __init__(
        self,
        stages: list[PipelineStageProtocol],
        default_error_strategy: ErrorStrategy = ErrorStrategy.GRACEFUL,
        max_retries: int = 3,
        retry_delay: float = 1.0,
    ):
        """Initialize the pipeline executor.

        Args:
            stages: List of pipeline stages to execute
            default_error_strategy: Default error handling strategy
            max_retries: Maximum number of retries for RETRY strategy
            retry_delay: Initial delay between retries (exponential backoff)
        """
        self.stages = stages
        self.default_error_strategy = default_error_strategy
        self.max_retries = max_retries
        self.retry_delay = retry_delay

    async def execute(self, context: PipelineContext) -> PipelineContext:
        """Execute all pipeline stages in sequence.

        Args:
            context: Initial pipeline context

        Returns:
            Final pipeline context after all stages

        Raises:
            Exception: If a stage fails with FAIL_FAST error strategy
        """
        logger.info(
            "Starting pipeline execution",
            extra={
                "query_length": len(context.query),
                "num_stages": len(self.stages),
            },
        )

        for stage in self.stages:
            try:
                context = await self._execute_stage(stage, context)
            except Exception as exc:  # noqa: BLE001 — exception boundary: log error_type, then map to a typed error
                safe_error = PipelineExecutionError.from_exception(exc)
                logger.error(
                    "pipeline_execution_failed",
                    error_type=safe_error.error_type,
                )
                # If we reach here, error strategy was FAIL_FAST or an
                # unexpected executor failure. Re-raise only the safe summary.
                context.complete_stage(
                    stage.name,
                    status=StageStatus.FAILED,
                )
                raise safe_error from None

        logger.info(
            "Pipeline execution completed",
            extra={
                "duration_ms": context.total_duration_ms,
                "completed_stages": len(context.completed_stages),
                "failed_stages": len(context.failed_stages),
                "has_errors": context.has_errors,
            },
        )

        return context

    async def _execute_stage(
        self,
        stage: PipelineStageProtocol,
        context: PipelineContext,
        retry_count: int = 0,
    ) -> PipelineContext:
        """Execute a single pipeline stage with error handling.

        Args:
            stage: The stage to execute
            context: Current pipeline context
            retry_count: Current retry attempt count

        Returns:
            Updated pipeline context

        Raises:
            Exception: If error strategy is FAIL_FAST
        """
        stage_name = stage.name

        logger.debug(
            "Starting stage execution",
            extra={
                "stage": stage_name,
                "retry_count": retry_count,
            },
        )

        context.start_stage(stage_name)

        try:
            # Execute the stage
            updated_context = await stage.process(context)

            # Mark as completed
            updated_context.complete_stage(stage_name, status=StageStatus.COMPLETED)

            # A stage may return a *new* context without metrics for this
            # stage — the previous ``[...][-1]`` indexing raised IndexError
            # inside the success path, which the outer handler then
            # mis-reported as a stage failure.
            metric = next(
                (
                    m
                    for m in reversed(updated_context.stage_metrics)
                    if m.stage_name == stage_name
                ),
                None,
            )

            logger.info(
                "Stage execution completed",
                extra={
                    "stage": stage_name,
                    "duration_ms": metric.duration_ms if metric is not None else 0.0,
                },
            )

        except Exception as exc:  # noqa: BLE001 — step failures are handled by strategy
            logger.warning(
                "stage_execution_failed",
                error_type=safe_error_type(exc),
                retry_count=retry_count,
            )

            # Add error to context
            context.add_error(
                stage=stage_name,
                error=exc,
                recoverable=retry_count < self.max_retries,
                retry_count=retry_count,
            )

            # Apply error strategy
            return await self._handle_error(stage, context, exc, retry_count)
        else:
            return updated_context

    async def _handle_error(
        self,
        stage: PipelineStageProtocol,
        context: PipelineContext,
        error: Exception,
        retry_count: int,
    ) -> PipelineContext:
        """Handle stage execution error based on error strategy.

        Args:
            stage: The stage that failed
            context: Current pipeline context
            error: The exception that was raised
            retry_count: Current retry attempt count

        Returns:
            Updated pipeline context

        Raises:
            Exception: If error strategy is FAIL_FAST
        """
        strategy = self.default_error_strategy
        error_type = safe_error_type(error)

        if strategy == ErrorStrategy.FAIL_FAST:
            logger.error(
                "Failing fast due to stage error",
                extra={"error_type": error_type},
            )
            context.complete_stage(stage.name, status=StageStatus.FAILED)
            raise PipelineExecutionError(error_type) from None

        if strategy == ErrorStrategy.RETRY and retry_count < self.max_retries:
            # Exponential backoff
            delay = self.retry_delay * (2**retry_count)
            logger.info(
                "Retrying pipeline stage after delay",
                extra={
                    "retry_count": retry_count + 1,
                    "delay_seconds": delay,
                },
            )

            await asyncio.sleep(delay)

            # Complete the failed attempt
            context.complete_stage(stage.name, status=StageStatus.FAILED)

            # Retry
            return await self._execute_stage(stage, context, retry_count + 1)

        if strategy == ErrorStrategy.SKIP:
            logger.warning(
                "Skipping pipeline stage due to error",
                extra={"error_type": error_type},
            )
            context.add_warning(
                f"Skipped a pipeline stage due to an error ({error_type})"
            )
            context.complete_stage(stage.name, status=StageStatus.SKIPPED)
            return context

        if strategy in (ErrorStrategy.GRACEFUL, ErrorStrategy.FALLBACK):
            # FALLBACK and GRACEFUL share the degrade-and-continue
            # behaviour (no separate fallback implementation exists in
            # this executor); treating FALLBACK as "unknown" would have
            # hit the fallthrough block below.
            logger.warning(
                "Continuing with partial results after a pipeline stage error",
                extra={"error_type": error_type},
            )
            context.add_warning(
                f"A pipeline stage failed but execution is continuing ({error_type})",
            )
            context.complete_stage(stage.name, status=StageStatus.FAILED)
            return context

        # Default to graceful degradation.  The warning is deliberately
        # distinct from the handled strategies' wording so that a new
        # ErrorStrategy member added without handling is observable in
        # the context itself, not just in logs.
        logger.warning(
            "Unknown pipeline error strategy; using graceful degradation",
            extra={"error_type": error_type},
        )
        context.add_warning(
            f"Pipeline stage failure handled with graceful degradation ({error_type})",
        )
        context.complete_stage(stage.name, status=StageStatus.FAILED)
        return context

    async def execute_parallel(
        self,
        context: PipelineContext,
        stages: list[PipelineStageProtocol] | None = None,
    ) -> PipelineContext:
        """Execute multiple stages in parallel.

        Args:
            context: Pipeline context
            stages: Stages to execute in parallel (default: all stages)

        Returns:
            Updated pipeline context with results from all parallel stages
        """
        if stages is None:
            stages = self.stages

        logger.info(
            "Starting parallel stage execution",
            extra={
                "num_stages": len(stages),
            },
        )

        # Execute all stages in parallel
        tasks = [self._execute_stage(stage, context) for stage in stages]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        # Merge results
        for i, result in enumerate(results):
            if isinstance(result, Exception):
                logger.error(
                    "parallel_stage_execution_failed",
                    error_type=PipelineExecutionError.from_exception(result).error_type,
                )
                context.add_error(
                    stage=stages[i].name,
                    error=result,
                    recoverable=False,
                )
            elif isinstance(result, PipelineContext):
                # A stage may return a *new* context; merge its state back
                # into the shared context instead of letting the last
                # result silently discard the other stages' work.  The
                # shared context's RUNNING metric was started before the
                # stage ran — complete it here, otherwise it dangles.
                if result is not context:
                    context.complete_stage(stages[i].name, status=StageStatus.COMPLETED)
                context = self._merge_context(context, result)

        # Sequential execute() raises on FAIL_FAST — parallel must too,
        # otherwise the strategy is silently ignored.
        if self.default_error_strategy == ErrorStrategy.FAIL_FAST:
            for result in results:
                if isinstance(result, Exception):
                    safe_error = PipelineExecutionError.from_exception(result)
                    raise safe_error from None

        return context

    @staticmethod
    def _merge_context(
        target: PipelineContext, source: PipelineContext
    ) -> PipelineContext:
        """Merge *source* context state into *target*.

        Stages contractually may return a new context object.  In
        parallel execution every stage receives the *same* shared
        context, so state produced on a returned copy must be merged
        back or the other stages' results are lost.
        """
        if source is target:
            return target

        # Identity-guarded: a stage may build its copy via
        # ``dataclasses.replace(ctx)``, which shares the list/dict
        # objects — extending/merging them into themselves would
        # duplicate every entry.
        if source.transformed_queries is not target.transformed_queries:
            target.transformed_queries.extend(source.transformed_queries)
        if source.chunks is not target.chunks:
            target.chunks.extend(source.chunks)
        if source.retrieved_chunks is not target.retrieved_chunks:
            target.retrieved_chunks.extend(source.retrieved_chunks)
        if source.optimized_chunks is not target.optimized_chunks:
            target.optimized_chunks.extend(source.optimized_chunks)
        if source.synthesis_result is not None:
            target.synthesis_result = source.synthesis_result
        if source.quality_metrics is not None:
            target.quality_metrics = source.quality_metrics
        if source.routing_decision is not None:
            target.routing_decision = source.routing_decision
        if source.intent is not None:
            target.intent = source.intent
        if source.metadata is not target.metadata:
            target.metadata.update(source.metadata)
        if source.token_usage is not target.token_usage:
            for operation, tokens in source.token_usage.items():
                target.record_token_usage(operation, tokens)
        if source.cache_hits is not target.cache_hits:
            for cache_key, hit in source.cache_hits.items():
                target.record_cache_hit(cache_key, hit)
        if source.errors is not target.errors:
            target.errors.extend(source.errors)
        if source.warnings is not target.warnings:
            target.warnings.extend(source.warnings)
        if source.stage_metrics is not target.stage_metrics:
            target.stage_metrics.extend(source.stage_metrics)
        return target
