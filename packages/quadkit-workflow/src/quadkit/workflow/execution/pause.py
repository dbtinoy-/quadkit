"""Pause-state checkpoint contract for durable workflow pauses.

A workflow that pauses for human input must persist its state *before* the
pause surfaces, so a caller (or a completely different process) can resume the
run from the identifier it received.  That is the contract this module
defines (:class:`CheckpointStoreProtocol`) — it is deliberately **not** the
content-addressed store in :mod:`quadkit.workflow.checkpoint`
(``ContentCheckpointStoreProtocol``), which caches DAG stage outputs keyed by
input/config hashes and serves a different purpose.

Name note: ``quadkit.contracts.ai.experiment`` already ships an unrelated
``CheckpointStoreProtocol`` (AI experiment runs).  This one is scoped to
workflow pauses and is only exported from the workflow package; import it from
:mod:`quadkit.workflow` or :mod:`quadkit.workflow.execution.pause` to avoid
mixing the two.

Two kinds of implementation satisfy the contract:

* synchronous — :class:`~quadkit.workflow.execution.checkpoint.WorkflowCheckpoint`
  (in-memory, used as the engine default);
* asynchronous — :class:`~quadkit.workflow.execution.pause_database.DatabasePauseCheckpointStore`
  (SQL-backed, durable across restarts).

The engine awaits a store result only when it is awaitable, so both shapes are
usable without an adapter.

Example::

    from quadkit.workflow import WorkflowEngine
    from quadkit.workflow.execution.checkpoint import WorkflowCheckpoint

    engine = WorkflowEngine(
        name="approval",
        nodes={...},
        edges=[...],
        entry_node="lookup",
        terminal_conditions={"credit": None},
        checkpoint_store=WorkflowCheckpoint(),
    )

    try:
        await engine.execute("refund order 42")
    except HumanInputRequiredError as paused:
        # ``paused.checkpoint_id`` can be handed to another process.
        saved = paused.checkpoint_id
"""

from __future__ import annotations

from collections.abc import Awaitable, Mapping
import inspect
from typing import Any, Protocol, TypeVar, runtime_checkable

__all__ = [
    "CheckpointState",
    "CheckpointStoreProtocol",
    "resolve_store_result",
]

CheckpointState = dict[str, Any]
"""Plain-dict snapshot of a :class:`~quadkit.workflow.graph.state.WorkflowState`."""

_T = TypeVar("_T")


@runtime_checkable
class CheckpointStoreProtocol(Protocol):
    """Store contract for workflow **pause** state.

    A paused run is identified by the ``checkpoint_id`` returned from
    :meth:`save`; the same identifier is carried on
    :class:`~quadkit.workflow.exceptions.HumanInputRequiredError` and accepted
    by :meth:`quadkit.workflow.graph.engine.WorkflowEngine.resume`.

    Implementations may be synchronous or asynchronous (see the module
    docstring) — the engine resolves both.
    """

    def save(self, state: Mapping[str, Any]) -> str | Awaitable[str]:
        """Persist *state* and return the checkpoint identifier.

        Args:
            state: Paused workflow state snapshot.

        Returns:
            The checkpoint identifier to resume from (directly or awaitably).
        """
        ...

    def load(
        self, checkpoint_id: str
    ) -> CheckpointState | Awaitable[CheckpointState | None] | None:
        """Return the state stored under *checkpoint_id*.

        Args:
            checkpoint_id: Identifier returned by :meth:`save`.

        Returns:
            The state snapshot, or ``None`` when the identifier is unknown
            (directly or awaitably).
        """
        ...


async def resolve_store_result(value: _T | Awaitable[_T]) -> _T:
    """Resolve a store result that may or may not be awaitable.

    Args:
        value: Plain value returned by a synchronous store, or the awaitable
            returned by an asynchronous one.

    Returns:
        The resolved value.
    """
    if inspect.isawaitable(value):
        resolved: _T = await value
        return resolved
    return value
