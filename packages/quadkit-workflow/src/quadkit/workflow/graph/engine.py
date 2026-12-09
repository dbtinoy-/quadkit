"""Workflow graph execution engine."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from contextvars import ContextVar
from copy import deepcopy
import time
from typing import TYPE_CHECKING, Any
from uuid import UUID

from quadkit.logging import get_logger, safe_error_type
from quadkit.result import Err, Ok, Result
from quadkit.workflow.config import GraphConfig
from quadkit.workflow.exceptions import (
    CycleDetectedError,
    GraphExecutionError,
    GraphTimeoutError,
    GraphValidationError,
    HumanInputRequiredError,
    NodeExecutionError,
    WorkflowStateError,
)
from quadkit.workflow.execution.checkpoint import WorkflowCheckpoint
from quadkit.workflow.execution.pause import (
    CheckpointState,
    CheckpointStoreProtocol,
    resolve_store_result,
)
from quadkit.workflow.graph.policy import NodeExecutionPolicy
from quadkit.workflow.graph.state import WorkflowState
from quadkit.workflow.types import GraphResult, NodeResult

if TYPE_CHECKING:
    from quadkit.workflow.execution.pause_single_use import SingleUsePauseInspection
    from quadkit.workflow.graph.edge import WorkflowEdge
    from quadkit.workflow.graph.node import AbstractWorkflowNode

logger = get_logger(__name__)

_pause_checkpoint_id: ContextVar[str | None] = ContextVar(
    "workflow_pause_checkpoint_id", default=None
)


class _WorkflowDeadlineExceededError(TimeoutError):
    """The total workflow deadline was observed at a traversal boundary."""


def _check_deadline(deadline: float | None) -> None:
    if deadline is not None and time.monotonic() >= deadline:
        raise _WorkflowDeadlineExceededError


def _raise_if_cancelling() -> None:
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        raise asyncio.CancelledError


async def _invoke_node(node: Any, state: dict[str, Any]) -> Any:
    """Do not treat a node that swallowed a pending cancellation as complete."""
    _raise_if_cancelling()
    try:
        result = await node.execute(state)
    except Exception:  # noqa: BLE001 — re-raised; a swallowed CancelledError is checked before letting it escape
        _raise_if_cancelling()
        raise
    _raise_if_cancelling()
    return result


def _validate_resume_key(value: object) -> str:
    """Keep human input out of engine-owned workflow state."""
    if type(value) is not str or not value.strip() or value.startswith("_"):
        raise ValueError("Workflow response key must be a nonempty public state key")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("Workflow response key must be valid UTF-8") from None
    return value


class WorkflowEngine:
    """Async directed-graph workflow executor.

    Construct via :class:`~quadkit.workflow.graph.builder.WorkflowBuilder`.

    Args:
        name: Display name for logging and checkpointing.
        nodes: Dict mapping node name to node instance.
        edges: List of all edges in the graph.
        entry_node: Name of the starting node.
        terminal_conditions: Mapping of terminal node name to optional
            condition callable (state) -> bool. If None the node is always terminal.
        config: Runtime configuration.
        version: Definition version stamped on every checkpoint so a resumed
            run cannot continue on a changed graph.
        checkpoint_store: Pause-state store. Defaults to an in-memory
            :class:`~quadkit.workflow.execution.checkpoint.WorkflowCheckpoint`;
            pass a database-backed store for pauses that survive a restart.
    """

    def __init__(
        self,
        name: str,
        nodes: dict[str, AbstractWorkflowNode],
        edges: list[WorkflowEdge],
        entry_node: str,
        terminal_conditions: dict[str, Any],
        config: GraphConfig | None = None,
        version: int = 1,
        checkpoint_store: CheckpointStoreProtocol | None = None,
        node_policies: dict[str, NodeExecutionPolicy] | None = None,
    ) -> None:
        if type(name) is not str or not name.strip():
            raise ValueError("Workflow name must be a nonempty string")
        if type(version) is not int or version < 1:
            raise ValueError("Workflow version must be a positive integer")
        self._name = name
        self._nodes = nodes
        self._edges = edges
        self._entry_node = entry_node
        self._terminal_conditions = terminal_conditions
        self._config = config or GraphConfig()
        self._version = version
        self._checkpoint_store: CheckpointStoreProtocol = (
            checkpoint_store if checkpoint_store is not None else WorkflowCheckpoint()
        )
        # Default every node to fail-fast; explicit policies override.
        self._node_policies: dict[str, NodeExecutionPolicy] = {
            n: NodeExecutionPolicy(on_error="fail") for n in nodes
        }
        if node_policies:
            for n, p in node_policies.items():
                if n in self._node_policies:
                    self._node_policies[n] = p
        self._adj: dict[str, list[WorkflowEdge]] = {}
        for edge in edges:
            self._adj.setdefault(edge.source, []).append(edge)

    @property
    def name(self) -> str:
        """Workflow display name used in logs and checkpoints."""
        return self._name

    @property
    def version(self) -> int:
        """Definition schema version — incremented when the graph structure changes incompatibly."""
        return self._version

    @property
    def checkpoint_store(self) -> CheckpointStoreProtocol:
        """Store that paused runs are persisted to and resumed from."""
        return self._checkpoint_store

    async def execute(
        self,
        input: str,
        *,
        config: GraphConfig | None = None,
        state: dict[str, Any] | None = None,
        pause_checkpoint_id: str | None = None,
    ) -> Result[GraphResult, GraphExecutionError]:
        """Execute the workflow from the entry node.

        Args:
            input: User input string injected as state["input"].
            config: Optional per-call config override.
            state: Optional public initial state. Keys must be strings and
                may not begin with ``_``; use :meth:`resume` for checkpoints.
            pause_checkpoint_id: Optional pre-persisted fresh ID for the next
                pause, only with the single-use SQL store. Inspect after an
                ambiguous save; it does not make node effects transactional.

        Returns:
            Ok(GraphResult) or Err(GraphExecutionError) on failure.

        Raises:
            ValueError: If initial state contains a non-string or internal key.
        """
        if state is not None and (
            not isinstance(state, dict)
            or any(type(key) is not str or key.startswith("_") for key in state)
        ):
            raise ValueError("Initial workflow state must use public string keys")
        self._validate_pause_checkpoint_id(pause_checkpoint_id)
        return await self._execute(
            input, config=config, state=state, pause_checkpoint_id=pause_checkpoint_id
        )

    def _validate_pause_checkpoint_id(self, checkpoint_id: str | None) -> None:
        if checkpoint_id is None:
            return
        from quadkit.workflow.execution.pause_database import _id
        from quadkit.workflow.execution.pause_single_use import (
            SingleUseDatabasePauseCheckpointStore,
        )

        if type(self._checkpoint_store) is not SingleUseDatabasePauseCheckpointStore:
            raise TypeError("A known pause ID requires a single-use SQL pause store")
        _id(checkpoint_id)

    async def _execute(
        self,
        input: str,
        *,
        config: GraphConfig | None = None,
        state: dict[str, Any] | None = None,
        pause_checkpoint_id: str | None = None,
    ) -> Result[GraphResult, GraphExecutionError]:
        token = _pause_checkpoint_id.set(pause_checkpoint_id)
        try:
            return await self._execute_inner(input, config=config, state=state)
        finally:
            _pause_checkpoint_id.reset(token)

    async def _execute_inner(
        self,
        input: str,
        *,
        config: GraphConfig | None = None,
        state: dict[str, Any] | None = None,
    ) -> Result[GraphResult, GraphExecutionError]:
        """Execute a fresh or validated resumed state without public input filtering."""
        _raise_if_cancelling()
        cfg = config or self._config
        wf_state = WorkflowState(input=input, initial=state)
        # Stamp the definition version so it can be validated on resume.
        wf_state["_definition_version"] = self._version
        wf_state["_workflow_name"] = self._name
        node_results: list[NodeResult] = []
        start = time.monotonic()

        logger.info("workflow_start")
        deadline = start + cfg.total_timeout if cfg.total_timeout > 0 else None

        try:
            if deadline is not None:
                await asyncio.wait_for(
                    self._run(cfg, wf_state, node_results, deadline=deadline),
                    timeout=max(0, deadline - time.monotonic()),
                )
            else:
                await self._run(cfg, wf_state, node_results)
            _raise_if_cancelling()
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError
        except TimeoutError:
            _raise_if_cancelling()
            return Err(GraphTimeoutError(cfg.total_timeout))
        except HumanInputRequiredError:
            _raise_if_cancelling()
            raise
        except (
            NodeExecutionError,
            CycleDetectedError,
            GraphValidationError,
        ) as exc:
            _raise_if_cancelling()
            logger.warning(
                "workflow_execution_failed",
                error_type=safe_error_type(exc),
            )
            raise
        except Exception as exc:  # noqa: BLE001 — workflow-failure boundary
            _raise_if_cancelling()
            # ANY unexpected error (KeyError, SDK errors, ...) becomes a
            # generic NodeExecutionError instead of escaping raw.
            logger.warning(
                "workflow_execution_failed",
                error_type=safe_error_type(exc),
            )
            raise NodeExecutionError("Workflow execution failed.") from None

        elapsed = (time.monotonic() - start) * 1000
        terminal = node_results[-1].node_name if node_results else None

        logger.info(
            "workflow_complete",
            iterations=wf_state.iteration,
            duration_ms=round(elapsed, 2),
            reached_terminal=terminal is not None,
        )

        return Ok(
            GraphResult(
                final_state=wf_state.as_dict(),
                node_results=node_results,
                iterations=wf_state.iteration,
                duration_ms=elapsed,
                terminated_at=terminal,
            )
        )

    async def resume(
        self,
        checkpoint: str | Mapping[str, Any],
        human_response: str,
        *,
        config: GraphConfig | None = None,
        response_key: str | None = None,
        pause_checkpoint_id: str | None = None,
    ) -> Result[GraphResult, GraphExecutionError]:
        """Resume a workflow paused at a human-in-the-loop node.

        Execution continues from the paused node (``_paused_at`` in the
        checkpoint) rather than the entry, so already-completed steps are
        not re-executed.

        Args:
            checkpoint: Either the ``checkpoint_id`` carried by
                :class:`~quadkit.workflow.exceptions.HumanInputRequiredError`
                (loaded from the engine's checkpoint store, so a fresh process
                can resume a persisted pause), or the state snapshot itself
                (the original calling convention).
            human_response: Human operator input.
            config: Optional per-call config override.
            response_key: State key to store the response under.  When
                omitted, the paused node's ``resume_key`` is used (the
                contract ``HumanNode`` exposes), defaulting to
                ``"human_response"``.
            pause_checkpoint_id: Optional fresh ID for the next pause when
                using the single-use SQL store; persist it before resuming.

        Returns:
            Ok(GraphResult) or Err(GraphExecutionError) on failure.

        Raises:
            WorkflowStateError: If *checkpoint* is an identifier the engine's
                checkpoint store does not hold.
            WorkflowVersionMismatchError: If the checkpoint was written against
                a different definition version.
        """
        if type(human_response) is not str:
            raise ValueError("Workflow human response must be a string")
        try:
            human_response.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError("Workflow human response must be valid UTF-8") from None
        if response_key is not None:
            response_key = _validate_resume_key(response_key)
        _raise_if_cancelling()
        self._validate_pause_checkpoint_id(pause_checkpoint_id)
        checkpoint_state = await self._load_checkpoint(checkpoint)
        _raise_if_cancelling()
        # Work on a copy — resume must not mutate the caller's checkpoint.
        resume_state = deepcopy(checkpoint_state)
        resumed_from = resume_state.get("_paused_at", self._entry_node)
        if (isinstance(checkpoint, str) and "_paused_at" not in resume_state) or (
            type(resumed_from) is not str or resumed_from not in self._nodes
        ):
            raise WorkflowStateError("Invalid workflow pause position.")

        if isinstance(checkpoint, str):
            iteration = resume_state.get("_iteration")
            history = resume_state.get("_history")
            if (
                type(iteration) is not int
                or iteration < 0
                or type(history) is not list
                or iteration != len(history)
                or any(
                    type(item) not in (list, tuple)
                    or len(item) != 2
                    or type(item[0]) is not str
                    or type(item[1]) is not dict
                    for item in history
                )
            ):
                raise WorkflowStateError("Invalid workflow checkpoint history.")

        # Guard: reject resume if the definition version has changed since the
        # instance was checkpointed.  A version mismatch means the graph
        # structure may have changed, making it unsafe to continue execution
        # from the stored checkpoint.
        # Resolve the response key: explicit argument > paused node's
        # resume_key contract > framework default.  Injecting the wrong
        # key would leave the human node paused forever.
        if response_key is None:
            paused_node = self._nodes.get(resumed_from)
            configured_key = getattr(paused_node, "resume_key", None)
            response_key = _validate_resume_key(
                configured_key if configured_key is not None else "human_response"
            )
        resume_state[response_key] = human_response

        checkpoint_name = checkpoint_state.get("_workflow_name")
        if (isinstance(checkpoint, str) or checkpoint_name is not None) and (
            type(checkpoint_name) is not str or checkpoint_name != self._name
        ):
            raise WorkflowStateError("Invalid workflow checkpoint identity.")
        checkpoint_version = checkpoint_state.get("_definition_version")
        if isinstance(checkpoint, str) and checkpoint_version is None:
            raise WorkflowStateError("Invalid workflow checkpoint version.")
        if checkpoint_version is not None and type(checkpoint_version) is not int:
            raise WorkflowStateError("Invalid workflow checkpoint version.")
        if checkpoint_version is not None and checkpoint_version != self._version:
            from quadkit.workflow.exceptions import WorkflowVersionMismatchError

            raise WorkflowVersionMismatchError(
                workflow_name=self._name,
                expected_version=int(checkpoint_version),
                actual_version=self._version,
            )

        resumed_state = {**resume_state, "_resumed_from": resumed_from}
        if isinstance(checkpoint, str):
            resumed_state["_checkpoint_id"] = checkpoint

        return await self._execute(
            input=str(resume_state.get("input", "")),
            config=config,
            state=resumed_state,
            pause_checkpoint_id=pause_checkpoint_id,
        )

    def _validate_single_use_snapshot(
        self, snapshot: dict[str, Any], *, observed: bool = False
    ) -> None:
        iteration, history = snapshot.get("_iteration"), snapshot.get("_history")
        paused = snapshot.get("_paused_at")
        if (
            type(paused) is not str
            or paused not in self._nodes
            or snapshot.get("_workflow_name") != self._name
            or type(snapshot.get("_definition_version")) is not int
            or type(iteration) is not int
            or iteration < 0
            or type(history) is not list
            or iteration != len(history)
            or any(
                type(item) not in (list, tuple)
                or len(item) != 2
                or type(item[0]) is not str
                or type(item[1]) is not dict
                for item in history
            )
        ):
            label = "observed" if observed else "claimed"
            raise WorkflowStateError(f"Invalid {label} workflow checkpoint.")

    async def resume_once(
        self,
        checkpoint_id: str,
        human_response: str,
        *,
        claim_id: UUID,
        config: GraphConfig | None = None,
        response_key: str | None = None,
        pause_checkpoint_id: str | None = None,
        expected: SingleUsePauseInspection | None = None,
    ) -> Result[GraphResult, GraphExecutionError]:
        """Claim an opt-in SQL pause once, then attempt continuation.

        A claim can commit before cancellation, validation failure or process
        death. It does not fence side effects or automatically recover a run.
        Reconcile interrupted claims rather than replaying them blindly. To
        identify a subsequent ambiguous pause save, provide and pre-persist a
        fresh ``pause_checkpoint_id`` distinct from the claimed checkpoint.
        """
        from quadkit.serialization.strict_json import strict_json_loads
        from quadkit.workflow.execution.pause_database import _state_to_json
        from quadkit.workflow.execution.pause_single_use import (
            SingleUseDatabasePauseCheckpointStore,
            SingleUsePauseInspection,
        )

        if (
            not isinstance(
                self._checkpoint_store, SingleUseDatabasePauseCheckpointStore
            )
            or type(self._checkpoint_store) is not SingleUseDatabasePauseCheckpointStore
        ):
            raise TypeError("resume_once requires a single-use SQL pause store")
        if type(human_response) is not str:
            raise ValueError("Workflow human response must be a string")
        try:
            human_response.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError("Workflow human response must be valid UTF-8") from None
        if response_key is not None:
            response_key = _validate_resume_key(response_key)
        _raise_if_cancelling()
        self._validate_pause_checkpoint_id(pause_checkpoint_id)
        if pause_checkpoint_id is not None and pause_checkpoint_id == checkpoint_id:
            raise ValueError("The next pause requires a fresh checkpoint ID")
        if expected is not None:
            if (
                type(expected) is not SingleUsePauseInspection
                or expected.checkpoint_id != checkpoint_id
                or expected.claim_id is not None
                or type(expected.state) is not dict
            ):
                raise ValueError("Expected an unclaimed checkpoint inspection")
            detached = strict_json_loads(_state_to_json(expected.state))
            self._validate_single_use_snapshot(detached, observed=True)
            if detached["_definition_version"] != self._version:
                from quadkit.workflow.exceptions import WorkflowVersionMismatchError

                raise WorkflowVersionMismatchError(
                    workflow_name=self._name,
                    expected_version=detached["_definition_version"],
                    actual_version=self._version,
                )
            if response_key is None:
                paused_node = self._nodes[detached["_paused_at"]]
                configured_key = getattr(paused_node, "resume_key", None)
                _validate_resume_key(
                    configured_key if configured_key is not None else "human_response"
                )
            expected = SingleUsePauseInspection(checkpoint_id, None, detached)
            snapshot = await self._checkpoint_store.claim_once(
                checkpoint_id, claim_id, expected=expected
            )
        else:
            snapshot = await self._checkpoint_store.claim_once(checkpoint_id, claim_id)
        _raise_if_cancelling()
        if snapshot is None:
            raise WorkflowStateError(
                "Workflow checkpoint is absent, changed or already claimed."
            )
        self._validate_single_use_snapshot(snapshot)
        snapshot["_checkpoint_id"] = checkpoint_id
        return await self.resume(
            snapshot,
            human_response,
            config=config,
            response_key=response_key,
            pause_checkpoint_id=pause_checkpoint_id,
        )

    async def _load_checkpoint(
        self, checkpoint: str | Mapping[str, Any]
    ) -> CheckpointState:
        """Resolve a resume argument into a checkpoint state snapshot.

        Args:
            checkpoint: Checkpoint identifier or a state snapshot.

        Returns:
            The paused state snapshot.

        Raises:
            WorkflowStateError: If the identifier is unknown to the store.
        """
        if not isinstance(checkpoint, str):
            return dict(checkpoint)

        try:
            loaded = await resolve_store_result(self._checkpoint_store.load(checkpoint))
        except Exception:  # noqa: BLE001 — re-raised; a swallowed CancelledError while loading is checked before letting it escape
            _raise_if_cancelling()
            raise
        _raise_if_cancelling()
        if loaded is None:
            logger.warning("workflow_checkpoint_not_found")
            raise WorkflowStateError("Workflow checkpoint was not found.")
        return dict(loaded)

    async def _run(
        self,
        cfg: GraphConfig,
        state: WorkflowState,
        node_results: list[NodeResult],
        *,
        deadline: float | None = None,
    ) -> None:
        """Main traversal loop."""
        # On resume, continue from the paused node (stamped by
        # WorkflowEngine.resume) rather than re-running from the entry —
        # re-executing completed nodes would repeat their side effects.
        resumed_from = state.get("_resumed_from")
        if resumed_from and resumed_from in self._nodes:
            current_names: list[str] = [resumed_from]
        else:
            current_names = [self._entry_node]

        aligned = self._wave_topology_is_aligned(current_names[0])
        visited_steps = state.iteration
        while current_names:
            _raise_if_cancelling()
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError
            if len(current_names) > 1 and not aligned:
                raise GraphValidationError(
                    "Multi-node wave has a cycle or unequal-depth convergence."
                )
            # Reserve the entire wave before starting it; failed/skip nodes still
            # consume the budget so a failing cycle cannot run indefinitely.
            if visited_steps + len(current_names) > cfg.max_iterations:
                raise CycleDetectedError(
                    visited_steps,
                    node=current_names[0],
                )
            visited_steps += len(current_names)

            if len(current_names) == 1:
                next_node_name = current_names[0]
                policy = self._node_policies.get(
                    next_node_name, NodeExecutionPolicy(on_error="fail")
                )
                result = await self._execute_node(
                    cfg, state, next_node_name, policy, deadline=deadline
                )
                _raise_if_cancelling()
                if deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError
                node_results.append(result)
                results = [result]
                if result.error:
                    if policy.on_error == "skip":
                        # Record error in state and continue with empty output.
                        self._record_skipped_error(state, next_node_name, result.error)
                    else:
                        # "fail" (default) and exhausted "retry" → halt.
                        raise NodeExecutionError(result.error, node=next_node_name)
            else:
                results = await self._execute_parallel(
                    cfg, state, current_names, deadline=deadline
                )
                _raise_if_cancelling()
                if deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError
                node_results.extend(results)
                errors = [r for r in results if r.error]
                if errors:
                    # Parallel: honor per-node policies; only raise when an
                    # errored node's policy is "fail" (retry is exhausted
                    # inside _execute_node before returning an error).
                    failing = [
                        r
                        for r in errors
                        if self._node_policies.get(
                            r.node_name, NodeExecutionPolicy(on_error="fail")
                        ).on_error
                        != "skip"
                    ]
                    for r in errors:
                        if (
                            self._node_policies.get(
                                r.node_name, NodeExecutionPolicy(on_error="fail")
                            ).on_error
                            == "skip"
                        ):
                            self._record_skipped_error(
                                state, r.node_name, r.error or "skipped"
                            )
                    if failing:
                        raise NodeExecutionError(
                            failing[0].error or "Workflow branch failed.",
                            node=failing[0].node_name,
                        )

            # Route every completed branch, not only the last result. A target
            # reached from several nodes in the same wave runs once next wave.
            next_names: list[str] = []
            seen: set[str] = set()
            for result in results:
                if self._is_terminal(result.node_name, state):
                    continue
                for target in self._next_nodes(result.node_name, state):
                    if target not in seen:
                        seen.add(target)
                        next_names.append(target)
            current_names = next_names
            if not current_names:
                logger.debug("workflow_implicit_terminal", iteration=state.iteration)

    async def _execute_node(
        self,
        cfg: GraphConfig,
        state: WorkflowState,
        node_name: str,
        policy: NodeExecutionPolicy | None = None,
        *,
        allow_pause: bool = True,
        deadline: float | None = None,
    ) -> NodeResult:
        """Execute a single node with optional timeout and per-node policy.

        When ``policy.on_error == "retry"``, retries up to ``policy.max_retries``
        additional attempts; the last result (success or failure) is returned.
        """
        policy = policy or NodeExecutionPolicy(on_error="fail")
        attempts = 1 + max(0, policy.max_retries if policy.on_error == "retry" else 0)
        last_result: NodeResult | None = None
        for attempt in range(attempts):
            _raise_if_cancelling()
            _check_deadline(deadline)
            if attempt > 0 and policy.retry_delay_seconds > 0:
                await asyncio.sleep(policy.retry_delay_seconds)
                _raise_if_cancelling()
                _check_deadline(deadline)
            last_result = await self._execute_node_once(
                cfg, state, node_name, allow_pause=allow_pause, deadline=deadline
            )
            _raise_if_cancelling()
            _check_deadline(deadline)
            if not last_result.error:
                if attempt > 0:
                    logger.info(
                        "node_execute_recovered_after_retry",
                        node=node_name,
                        attempt=attempt + 1,
                    )
                return last_result
            logger.warning(
                "node_execute_attempt_failed",
                node=node_name,
                attempt=attempt + 1,
                attempts_total=attempts,
                on_error=policy.on_error,
            )
        # All attempts exhausted — last_result carries the final error.
        assert last_result is not None
        return last_result

    async def _execute_node_once(
        self,
        cfg: GraphConfig,
        state: WorkflowState,
        node_name: str,
        *,
        allow_pause: bool = True,
        deadline: float | None = None,
    ) -> NodeResult:
        """Execute a single node once (single attempt, no retry)."""
        node = self._nodes.get(node_name)
        if node is None:
            return NodeResult(
                node_name=node_name,
                output={},
                error="Workflow node is not configured.",
            )

        start = time.monotonic()
        node_deadline = start + cfg.node_timeout if cfg.node_timeout > 0 else None
        logger.debug("node_execute_start")

        def timeout_result() -> NodeResult:
            return NodeResult(
                node_name=node_name,
                output={},
                duration_ms=(time.monotonic() - start) * 1000,
                error="Workflow node timed out.",
            )

        try:
            _raise_if_cancelling()
            _check_deadline(deadline)
            if node_deadline is not None:
                output = await asyncio.wait_for(
                    _invoke_node(node, state.as_dict()),
                    timeout=max(0, node_deadline - time.monotonic()),
                )
                _raise_if_cancelling()
                _check_deadline(deadline)
                if time.monotonic() >= node_deadline:
                    raise TimeoutError
            else:
                output = await _invoke_node(node, state.as_dict())

            _raise_if_cancelling()
            _check_deadline(deadline)
            state.merge(output)
            state.record(node_name, output)
            elapsed = (time.monotonic() - start) * 1000
            logger.debug(
                "node_execute_done",
                duration_ms=round(elapsed, 2),
            )
            return NodeResult(node_name=node_name, output=output, duration_ms=elapsed)

        except _WorkflowDeadlineExceededError:
            raise
        except TimeoutError:
            _raise_if_cancelling()
            _check_deadline(deadline)
            return timeout_result()
        except HumanInputRequiredError as paused:
            _raise_if_cancelling()
            _check_deadline(deadline)
            if node_deadline is not None and time.monotonic() >= node_deadline:
                return timeout_result()
            if not allow_pause:
                # A single-node checkpoint cannot represent the rest of a wave.
                raise NodeExecutionError(
                    "Human pause within a multi-node wave is unsupported.",
                    node=node_name,
                ) from None
            # Persist-before-pause: the caller must receive an identifier it
            # can resume from (in another process), so the snapshot is written
            # before the pause surfaces.  A store failure is fatal — a pause
            # nobody can resume is worse than a failed run.
            state["_paused_at"] = node_name
            # Node-provided identifiers cannot prove the engine state was saved.
            try:
                paused.checkpoint_id = await self._persist_pause(state)
            except Exception:  # noqa: BLE001 — re-raised after the deadline is rechecked, so a pause is never recorded as complete
                _raise_if_cancelling()
                _check_deadline(deadline)
                raise
            _raise_if_cancelling()
            _check_deadline(deadline)
            raise
        except Exception as exc:  # noqa: BLE001 — node-failure boundary
            _raise_if_cancelling()
            _check_deadline(deadline)
            if node_deadline is not None and time.monotonic() >= node_deadline:
                return timeout_result()
            # ANY node error (KeyError, IndexError, SDK errors, ...) becomes
            # a failed NodeResult so the engine can report it uniformly.
            elapsed = (time.monotonic() - start) * 1000
            logger.warning(
                "node_execute_failed",
                error_type=safe_error_type(exc),
            )
            return NodeResult(
                node_name=node_name,
                output={},
                duration_ms=elapsed,
                error="Workflow node execution failed.",
            )

    async def _persist_pause(self, state: WorkflowState) -> str:
        """Persist the paused state and return its checkpoint identifier.

        Args:
            state: Paused workflow state (``_paused_at`` already stamped).

        Returns:
            The checkpoint identifier carried on the pause error.

        Raises:
            NodeExecutionError: If the store cannot persist the snapshot.
        """
        try:
            _raise_if_cancelling()
            known_id = _pause_checkpoint_id.get()
            if known_id is None:
                saved = self._checkpoint_store.save(deepcopy(state.as_dict()))
            else:
                from quadkit.workflow.execution.pause_single_use import (
                    SingleUseDatabasePauseCheckpointStore,
                )

                if (
                    type(self._checkpoint_store)
                    is not SingleUseDatabasePauseCheckpointStore
                ):
                    raise TypeError(
                        "A known pause ID requires a single-use SQL pause store"
                    )
                saved = self._checkpoint_store.save(
                    deepcopy(state.as_dict()), checkpoint_id=known_id
                )
            checkpoint_id = await resolve_store_result(saved)
            _raise_if_cancelling()
            if (
                type(checkpoint_id) is not str
                or not checkpoint_id.strip()
                or (known_id is not None and checkpoint_id != known_id)
            ):
                raise ValueError("Invalid checkpoint acknowledgement")
            return checkpoint_id
        except Exception as exc:  # noqa: BLE001 — store-failure boundary
            _raise_if_cancelling()
            logger.warning(
                "workflow_checkpoint_persist_failed",
                error_type=safe_error_type(exc),
            )
            raise NodeExecutionError(
                "Failed to persist the workflow pause checkpoint.",
                cause=exc,
            ) from exc

    @staticmethod
    def _record_skipped_error(
        state: WorkflowState,
        node_name: str,
        error: str,
    ) -> None:
        """Record an error for a skipped node in state without halting.

        The node's output stays ``{}`` (already the case since _execute_node
        returns output={} on error); errors are keyed under ``_node_errors``
        so downstream code / tests can inspect them.
        """
        errors: dict[str, str] = dict(state.get("_node_errors", {}))
        errors[node_name] = error
        state["_node_errors"] = errors
        logger.warning(
            "node_error_skipped",
            node=node_name,
            error=error,
        )

    async def _execute_parallel(
        self,
        cfg: GraphConfig,
        state: WorkflowState,
        node_names: list[str],
        *,
        deadline: float | None = None,
    ) -> list[NodeResult]:
        """Execute all wave nodes with bounded concurrency and owned cleanup."""
        if not cfg.parallel_branches:
            results = []
            for name in node_names:
                results.append(
                    await self._execute_node(
                        cfg,
                        state,
                        name,
                        self._node_policies.get(
                            name, NodeExecutionPolicy(on_error="fail")
                        ),
                        allow_pause=False,
                        deadline=deadline,
                    )
                )
            return results
        semaphore = asyncio.Semaphore(cfg.max_parallel_branches or len(node_names))

        async def run_node(name: str) -> NodeResult:
            async with semaphore:
                return await self._execute_node(
                    cfg,
                    state,
                    name,
                    self._node_policies.get(name, NodeExecutionPolicy(on_error="fail")),
                    allow_pause=False,
                    deadline=deadline,
                )

        tasks: list[asyncio.Task[NodeResult]] = []
        try:
            for name in node_names:
                coro = run_node(name)
                try:
                    task = asyncio.create_task(coro)
                except BaseException:  # noqa: BLE001 — the coroutine never started; closing it keeps asyncio from warning that it was never awaited
                    coro.close()
                    raise
                tasks.append(task)
            return list(await asyncio.gather(*tasks))
        finally:
            for task in tasks:
                if not task.done() and not task.cancelling():
                    task.cancel()
            if tasks:
                joined = asyncio.gather(*tasks, return_exceptions=True)
                interrupted = False
                while not joined.done():
                    try:
                        await asyncio.shield(joined)
                    except asyncio.CancelledError:
                        interrupted = True
                joined.result()
                if interrupted:
                    raise asyncio.CancelledError

    def _wave_topology_is_aligned(self, start: str) -> bool:
        """Check static depth alignment before permitting multi-node waves.

        Conditions and terminal predicates are deliberately ignored. Unaligned
        graphs can still traverse one active node at a time under the budget.
        """
        reachable = {start}
        pending = [start]
        branched = False
        for name in pending:
            targets = {edge.target for edge in self._adj.get(name, [])}
            branched = branched or len(targets) > 1
            for target in targets:
                if target not in reachable:
                    reachable.add(target)
                    pending.append(target)
        if not branched:
            return True
        levels = {start: 0}
        pending = [start]
        for name in pending:
            for edge in self._adj.get(name, []):
                level = levels[name] + 1
                if edge.target not in levels:
                    levels[edge.target] = level
                    pending.append(edge.target)
                elif levels[edge.target] != level:
                    return False
        return True

    def _next_nodes(self, current_node: str, state: WorkflowState) -> list[str]:
        """Return names of nodes to visit next, respecting edge conditions."""
        edges = self._adj.get(current_node, [])
        state_dict = state.as_dict()
        active = [e for e in edges if e.is_active(state_dict)]
        if not active:
            return []
        return [e.target for e in active]

    def _is_terminal(self, node_name: str, state: WorkflowState) -> bool:
        """Return True when node_name is a terminal node for current state."""
        if node_name not in self._terminal_conditions:
            return False
        condition = self._terminal_conditions[node_name]
        if condition is None:
            return True
        try:
            return bool(condition(state.as_dict()))
        except Exception as exc:  # noqa: BLE001 — condition error => non-terminal
            logger.warning(
                "terminal_condition_error",
                error_type=safe_error_type(exc),
            )
            return False

    def validate(self) -> None:
        """Validate the workflow graph structure.

        Raises:
            GraphValidationError: If the graph has structural problems.
        """
        if self._entry_node not in self._nodes:
            raise GraphValidationError("Workflow entry node is not configured.")
        for name in self._terminal_conditions:
            if name not in self._nodes:
                raise GraphValidationError("Workflow terminal node is not configured.")
        for edge in self._edges:
            if edge.source not in self._nodes:
                raise GraphValidationError("Workflow edge source is not configured.")
            if edge.target not in self._nodes:
                raise GraphValidationError("Workflow edge target is not configured.")


__all__ = ["WorkflowEngine"]
