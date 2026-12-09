"""In-memory workflow checkpoint store."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from typing import TYPE_CHECKING, Any, cast, overload
from uuid import uuid4

from quadkit.logging.factory import get_logger

if TYPE_CHECKING:
    from quadkit.workflow.graph.state import WorkflowState

logger = get_logger(__name__)


class WorkflowCheckpoint:
    """In-memory checkpoint store for workflow pause state.

    Implements :class:`~quadkit.workflow.execution.pause.CheckpointStoreProtocol`:
    :meth:`save` accepts a state and returns the checkpoint identifier, and
    :meth:`load` returns the snapshot for that identifier.  The historical
    :meth:`save` form — ``save(checkpoint_id, state)`` — keeps working and now
    returns the identifier it was given, so callers that already choose their
    own ids are unaffected.

    Args:
        max_size: Maximum number of checkpoints to keep.
            Oldest entries are evicted once the limit is reached.
            0 means unlimited.
    """

    def __init__(self, max_size: int = 512) -> None:
        if type(max_size) is not int or max_size < 0:
            raise ValueError("max_size must be a non-negative integer")
        self._store: dict[str, dict[str, Any]] = {}
        self._order: list[str] = []
        self._max_size = max_size

    @overload
    def save(self, state: WorkflowState | Mapping[str, Any], /) -> str: ...

    @overload
    def save(
        self,
        checkpoint_id: str,
        state: WorkflowState | Mapping[str, Any],
        /,
    ) -> str: ...

    def save(
        self,
        checkpoint_id_or_state: str | WorkflowState | Mapping[str, Any],
        state: WorkflowState | Mapping[str, Any] | None = None,
        /,
    ) -> str:
        """Persist a snapshot of state and return its checkpoint identifier.

        Called as ``save(state)`` the identifier is generated; called as
        ``save(checkpoint_id, state)`` the caller's identifier is used.

        Args:
            checkpoint_id_or_state: State to snapshot, or an explicit
                checkpoint identifier when *state* is also given.
            state: Workflow state to snapshot (legacy two-argument form).

        Returns:
            The checkpoint identifier the state was stored under.

        Raises:
            TypeError: If the arguments do not match either supported form.
        """
        if state is None:
            if isinstance(checkpoint_id_or_state, str):
                raise TypeError("save() requires a state when given a checkpoint id.")
            checkpoint_id = uuid4().hex
            checkpoint = checkpoint_id_or_state
        else:
            if not isinstance(checkpoint_id_or_state, str):
                raise TypeError("save() checkpoint_id must be a string.")
            checkpoint_id = checkpoint_id_or_state
            checkpoint = state

        snapshot = _snapshot(checkpoint)
        if checkpoint_id in self._store:
            self._store[checkpoint_id] = snapshot
            logger.debug("checkpoint_updated")
            return checkpoint_id

        if self._max_size and len(self._order) >= self._max_size:
            evicted = self._order.pop(0)
            del self._store[evicted]
            logger.debug("checkpoint_evicted")

        self._store[checkpoint_id] = snapshot
        self._order.append(checkpoint_id)
        logger.debug("checkpoint_saved")
        return checkpoint_id

    def load(self, checkpoint_id: str) -> dict[str, Any] | None:
        """Retrieve the state snapshot for checkpoint_id.

        Args:
            checkpoint_id: Identifier to look up.

        Returns:
            The raw state dict if found, otherwise None.
        """
        snapshot = self._store.get(checkpoint_id)
        if snapshot is None:
            logger.debug("checkpoint_miss")
        else:
            logger.debug("checkpoint_loaded")
        return deepcopy(snapshot)

    def delete(self, checkpoint_id: str) -> bool:
        """Remove a checkpoint entry.

        Args:
            checkpoint_id: Identifier to remove.

        Returns:
            True if an entry was removed, False if not found.
        """
        if checkpoint_id not in self._store:
            return False
        del self._store[checkpoint_id]
        try:
            self._order.remove(checkpoint_id)
        except ValueError:
            pass
        logger.debug("checkpoint_deleted")
        return True

    def __len__(self) -> int:
        """Return the number of active checkpoints."""
        return len(self._store)

    def __contains__(self, checkpoint_id: str) -> bool:
        """Check whether checkpoint_id has been saved."""
        return checkpoint_id in self._store


def _snapshot(
    checkpoint: WorkflowState | Mapping[str, Any],
) -> dict[str, Any]:
    """Return a plain-dict snapshot of *checkpoint*.

    Structural rather than ``isinstance`` so this module never imports the
    graph package at runtime (``graph.engine`` imports this module).
    """
    as_dict = getattr(checkpoint, "as_dict", None)
    if callable(as_dict):
        return deepcopy(dict(as_dict()))
    return deepcopy(dict(cast("Mapping[str, Any]", checkpoint)))


__all__ = ["WorkflowCheckpoint"]
