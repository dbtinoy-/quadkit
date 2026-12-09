"""In-process business process pipeline execution.

.. note::
    **Boundary with quadkit-tasks workflows:**

    This module provides synchronous in-process pipeline orchestration for
    multi-step business processes (validation → enrichment → persistence).

    For queue-backed background job chaining, use
    ``quadkit.tasks.workflows`` instead.
"""

from __future__ import annotations

import asyncio
from collections import deque
import contextlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from quadkit.contracts.exceptions import PipelineExecutionError
from quadkit.logging import safe_error_type
from quadkit.primitives.pipeline import (
    PipelineContext,
    StepExecutionResult,
    StepStatus,
)
from quadkit.result import Err, Ok, Result
from quadkit.workflow.pipeline.checkpoints import (
    PipelineCheckpointError,
    clear_checkpoint,
    load_checkpoint,
    prepare_checkpoint,
    save_checkpoint,
)

if TYPE_CHECKING:
    from quadkit.contracts.infra.cache import CacheBackendProtocol
    from quadkit.workflow.pipeline.steps import PipelineStep


def _logger() -> Any:
    from quadkit.logging import get_logger

    return get_logger(__name__)


@dataclass(frozen=True)
class _PlanStep:
    name: str
    dependencies: tuple[str, ...]
    step: PipelineStep


class Pipeline:
    """Declarative pipeline for composing business workflows."""

    def __init__(
        self,
        name: str,
        steps: list[PipelineStep],
        checkpoint_store: CacheBackendProtocol | None = None,
    ) -> None:
        self.name = name
        self.steps = steps
        self._checkpoint_store = checkpoint_store
        self._checkpoint_active = False
        self._validate_pipeline()

    def add_step(self, step: PipelineStep) -> None:
        """Append a step only if the resulting plan is valid."""
        self.steps.append(step)
        try:
            self._validate_pipeline()
        except BaseException:  # noqa: BLE001 — pops the step it pushed, then re-raises
            self.steps.pop()
            raise

    def _validate_pipeline(self) -> None:
        """Validate the current pipeline structure and dependencies."""
        self._build_plan()

    def _build_plan(self) -> list[_PlanStep]:
        """Capture and topologically validate membership, names and dependencies."""
        plan: dict[str, _PlanStep] = {}
        for step in tuple(self.steps):
            name = step.name
            if type(name) is not str or not name.strip():
                raise ValueError("Pipeline step names must be nonempty strings.")
            if name in plan:
                raise ValueError("Duplicate step names are not allowed.")
            # A str/bytes dependency list would otherwise iterate char-by-char
            # below; bind through object so the runtime guard survives strict
            # typing even though the declared type is list[str].
            raw_dependencies: object = step.dependencies
            if isinstance(raw_dependencies, (str, bytes)):
                raise TypeError("Invalid pipeline step dependencies.")
            dependencies = tuple(step.dependencies)
            if any(type(dep) is not str or not dep.strip() for dep in dependencies):
                raise ValueError("Invalid pipeline step dependency.")
            plan[name] = _PlanStep(name, dependencies, step)

        indegree = dict.fromkeys(plan, 0)
        adjacency: dict[str, list[str]] = {name: [] for name in plan}
        for entry in plan.values():
            for dependency in entry.dependencies:
                if dependency not in plan:
                    raise ValueError("Pipeline contains an unknown step dependency.")
                indegree[entry.name] += 1
                adjacency[dependency].append(entry.name)
        queue = deque(name for name, degree in indegree.items() if degree == 0)
        ordered = []
        while queue:
            name = queue.popleft()
            ordered.append(plan[name])
            for dependent in adjacency[name]:
                indegree[dependent] -= 1
                if indegree[dependent] == 0:
                    queue.append(dependent)
        if len(ordered) != len(plan):
            raise ValueError("Circular dependency detected.")
        return ordered

    def _check_circular_dependencies(self) -> None:
        """Validate the current graph, including cycle detection."""
        self._build_plan()

    def _get_execution_order(self) -> list[PipelineStep]:
        """Get steps in dependency order using a validated snapshot."""
        return [entry.step for entry in self._build_plan()]

    def to_dot(self) -> str:
        """Return a Graphviz DOT representation of the pipeline execution graph.

        Nodes represent pipeline steps; directed edges represent declared
        dependencies (``dep → step``).  The output can be rendered with
        ``dot -Tpng`` or pasted into an online Graphviz viewer.

        Returns:
            A string containing valid Graphviz DOT source for the pipeline.

        Example::

            dot_src = pipeline.to_dot()
            # dot -Tsvg -o pipeline.svg <<< "$(python -c '...')"
        """
        safe_name = self.name.replace('"', '\\"')
        lines: list[str] = [
            f'digraph "{safe_name}" {{',
            "    rankdir=LR;",
            '    node [shape=box, style=filled, fillcolor="#dae8fc"];',
        ]
        for step in self.steps:
            safe_step = step.name.replace('"', '\\"')
            lines.append(f'    "{safe_step}";')

        for step in self.steps:
            safe_step = step.name.replace('"', '\\"')
            for dep in step.dependencies:
                safe_dep = dep.replace('"', '\\"')
                lines.append(f'    "{safe_dep}" -> "{safe_step}";')

        lines.append("}")
        return "\n".join(lines)

    async def execute(
        self,
        initial_context: PipelineContext | None = None,
        fail_fast: bool = True,
        *,
        checkpoint_id: str | None = None,
        checkpoint_version: str | None = None,
    ) -> Result[PipelineContext, Exception]:
        """Execute the pipeline; checkpointed runs require an identity and version."""
        store = self._checkpoint_store
        if store is not None:
            if self._checkpoint_active:
                return Err(
                    PipelineExecutionError(
                        "pipeline",
                        Exception("Pipeline checkpoint operation already active."),
                    )
                )
            self._checkpoint_active = True
        try:
            return await self._execute(
                initial_context, fail_fast, checkpoint_id, checkpoint_version, store
            )
        finally:
            if store is not None:
                self._checkpoint_active = False

    async def _execute(
        self,
        initial_context: PipelineContext | None,
        fail_fast: bool,
        checkpoint_id: str | None,
        checkpoint_version: str | None,
        checkpoint_store: CacheBackendProtocol | None,
    ) -> Result[PipelineContext, Exception]:
        try:
            execution_plan = self._build_plan()
        except Exception as exc:  # noqa: BLE001 — mutable plan validation boundary
            _logger().warning("pipeline_plan_invalid", error_type=safe_error_type(exc))
            return Err(
                PipelineExecutionError("pipeline", Exception("Invalid pipeline plan."))
            )
        context = initial_context or PipelineContext(self.name)
        completed_step_names: set[str] = set()
        restored: dict[str, Any] = {}
        checkpoint_key = ""
        checkpoint_identity: dict[str, str] = {}
        try:
            if checkpoint_store is not None:
                graph = [
                    {"name": entry.name, "dependencies": list(entry.dependencies)}
                    for entry in execution_plan
                ]
                checkpoint_key, legacy_key, checkpoint_identity = prepare_checkpoint(
                    self.name,
                    context,
                    checkpoint_id,
                    checkpoint_version,
                    graph,
                    fail_fast,
                )
                restored = await load_checkpoint(
                    checkpoint_store,
                    checkpoint_key,
                    legacy_key,
                    checkpoint_identity,
                    {entry.name: entry.dependencies for entry in execution_plan},
                )
            elif checkpoint_id is not None or checkpoint_version is not None:
                raise PipelineCheckpointError("Pipeline checkpoint store required")
        except PipelineCheckpointError:
            return Err(
                PipelineExecutionError(
                    "pipeline", Exception("Pipeline checkpoint failed.")
                )
            )
        context.start_time = asyncio.get_running_loop().time()

        try:
            step_results: list[StepExecutionResult[Any]] = []
            ready: set[str] = set()

            for entry in execution_plan:
                step, name = entry.step, entry.name
                if any(dependency not in ready for dependency in entry.dependencies):
                    step_results.append(
                        StepExecutionResult(
                            step_name=name,
                            status=StepStatus.FAILED,
                            error=Exception("Pipeline dependency not completed."),
                        )
                    )
                    if fail_fast:
                        break
                    continue
                # Do not expose checkpoint data until dependencies are ready.
                if name in restored:
                    context.set_step_result(name, restored[name])
                    completed_step_names.add(name)
                    ready.add(name)
                    step_results.append(
                        StepExecutionResult(
                            step_name=name,
                            status=StepStatus.SKIPPED,
                            skipped_reason="Resumed from checkpoint",
                        ),
                    )
                    continue

                try:
                    skip_result = await step.should_skip(context)
                    if not isinstance(skip_result, Result):
                        raise TypeError("Invalid skip result")
                    if skip_result.is_ok() and type(skip_result.unwrap()) is not bool:
                        raise TypeError("Invalid skip result")
                except Exception as exc:  # noqa: BLE001 — user skip hook boundary
                    skip_result = Err(exc)

                if skip_result.is_err():
                    step_results.append(
                        StepExecutionResult(
                            step_name=name,
                            status=StepStatus.FAILED,
                            error=Exception(
                                f"Pipeline step failed ({safe_error_type(skip_result.unwrap_err())})."
                            ),
                        ),
                    )
                    if fail_fast:
                        break
                    continue

                if skip_result.unwrap_or(False):
                    step_results.append(
                        StepExecutionResult(
                            step_name=name,
                            status=StepStatus.SKIPPED,
                            skipped_reason="Condition not met",
                        ),
                    )
                    continue

                start_time = asyncio.get_running_loop().time()
                step_results.append(
                    StepExecutionResult(
                        step_name=name,
                        status=StepStatus.RUNNING,
                    ),
                )

                try:
                    step_result: Result[Any, Exception]
                    if step.resilience is not None:
                        raw = await step.resilience.execute(step.execute, context)
                        step_result = raw if isinstance(raw, Result) else Ok(raw)
                    elif step.timeout is not None:
                        try:
                            step_value = await asyncio.wait_for(
                                step.execute(context), timeout=step.timeout
                            )
                            step_result = (
                                step_value
                                if isinstance(step_value, Result)
                                else Ok(step_value)
                            )
                        except TimeoutError as exc:
                            step_result = Err(exc)
                    else:
                        step_result = await step.execute(context)
                    duration = asyncio.get_running_loop().time() - start_time

                    if step_result.is_ok():
                        step_value = step_result.unwrap()
                        context.set_step_result(name, step_value)
                        completed_step_names.add(name)
                        ready.add(name)
                        step_results[-1] = StepExecutionResult(
                            step_name=name,
                            status=StepStatus.COMPLETED,
                            result=step_value,
                            duration=duration,
                        )
                        if checkpoint_store is not None:
                            await save_checkpoint(
                                checkpoint_store,
                                checkpoint_key,
                                checkpoint_identity,
                                {
                                    n: context.get_step_result(n)
                                    for n in completed_step_names
                                },
                            )
                    else:
                        error_result = await step.on_error(
                            context,
                            step_result.unwrap_err(),
                        )
                        if error_result.is_ok():
                            context.set_step_result(
                                name,
                                error_result.unwrap(),
                            )
                            ready.add(name)
                            completed_step_names.add(name)
                            step_results[-1] = StepExecutionResult(
                                step_name=name,
                                status=StepStatus.COMPLETED,
                                result=error_result.unwrap(),
                                duration=duration,
                            )
                            if checkpoint_store is not None:
                                await save_checkpoint(
                                    checkpoint_store,
                                    checkpoint_key,
                                    checkpoint_identity,
                                    {
                                        n: context.get_step_result(n)
                                        for n in completed_step_names
                                    },
                                )
                        else:
                            step_results[-1] = StepExecutionResult(
                                step_name=name,
                                status=StepStatus.FAILED,
                                error=Exception(
                                    f"Pipeline step failed ({safe_error_type(step_result.unwrap_err())})."
                                ),
                                duration=duration,
                            )
                            if fail_fast:
                                break

                except PipelineCheckpointError:
                    raise
                except Exception as e:  # noqa: BLE001 — step-failure boundary
                    # ANY step error (KeyError, SDK errors, ...) -> failed
                    # step result so fail_fast / continue semantics apply.
                    _logger().warning(
                        "pipeline_step_failed",
                        error_type=safe_error_type(e),
                    )
                    duration = asyncio.get_running_loop().time() - start_time
                    step_results[-1] = StepExecutionResult(
                        step_name=name,
                        status=StepStatus.FAILED,
                        error=Exception(
                            f"Pipeline step failed ({safe_error_type(e)})."
                        ),
                        duration=duration,
                    )
                    if fail_fast:
                        break

                finally:
                    # Cleanup every attempted step, including failed or cancelled
                    # execution and fail-fast breaks. It remains best-effort.
                    try:
                        raw_cleanup = await step.cleanup(context)
                        cleanup_result = (
                            raw_cleanup
                            if isinstance(raw_cleanup, Result)
                            else Ok(raw_cleanup)
                        )
                        if cleanup_result.is_err():
                            with contextlib.suppress(Exception):
                                _logger().warning(
                                    "pipeline_step_cleanup_failed",
                                    error_type=safe_error_type(
                                        cleanup_result.unwrap_err()
                                    ),
                                )
                    except Exception as exc:  # noqa: BLE001 — cleanup isolation
                        with contextlib.suppress(Exception):
                            _logger().warning(
                                "pipeline_step_cleanup_failed",
                                error_type=safe_error_type(exc),
                            )

            context.end_time = asyncio.get_running_loop().time()
            context.add_metadata("step_results", step_results)
            context.add_metadata(
                "total_duration",
                context.end_time - context.start_time,
            )

            failed_steps = list(
                filter(lambda r: r.status == StepStatus.FAILED, step_results),
            )
            if failed_steps:
                first_failure = failed_steps[0]
                return Err(
                    PipelineExecutionError(
                        "pipeline",
                        first_failure.error or Exception("Pipeline step failed."),
                    ),
                )

            # Successful completion clears this operation's checkpoint.
            if checkpoint_store is not None:
                await clear_checkpoint(checkpoint_store, checkpoint_key)

            return Ok(context)
        except PipelineCheckpointError:
            return Err(
                PipelineExecutionError(
                    "pipeline", Exception("Pipeline checkpoint failed.")
                )
            )
        except Exception as e:  # noqa: BLE001 — pipeline-failure boundary
            # ANY unexpected error becomes Err(PipelineExecutionError)
            # instead of escaping raw. CancelledError (BaseException) is
            # deliberately not caught.
            _logger().warning(
                "pipeline_execution_failed",
                error_type=safe_error_type(e),
            )
            return Err(
                PipelineExecutionError(
                    "pipeline",
                    Exception("Pipeline execution failed."),
                )
            )


__all__ = ["Pipeline"]
