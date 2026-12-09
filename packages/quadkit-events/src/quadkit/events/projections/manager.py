"""ProjectionProtocol manager for managing projection lifecycle.

The projection manager handles:
- ProjectionProtocol registration
- Event distribution
- Rebuild coordination
- Checkpoint management
"""

from __future__ import annotations

import asyncio
import contextlib
from copy import deepcopy
from typing import TYPE_CHECKING, Any, cast

from quadkit.events.exceptions import (
    ProjectionBuildError,
    ProjectionNotFoundError,
    ProjectionRebuildError,
)
from quadkit.events.projections.base import (
    ProjectionCheckpoint,
    ProjectionProtocol,
    ProjectionStatus,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from quadkit.events.messages.event import Event
    from quadkit.events.stores.base import EventStoreProtocol

from quadkit.logging import get_logger, safe_error_type

logger = get_logger(__name__)


class ProjectionManager:
    """Manages projection lifecycle and event distribution.

    The manager:
    - Registers and tracks projections
    - Distributes events to projections
    - Coordinates rebuilds from event history
    - Manages checkpoints

    Example:
        ```python
        manager = ProjectionManager(event_store)

        # Register projections
        manager.register(OrderSummaryProjection())
        manager.register(InventoryProjection())

        # Process an event (distributes to all relevant projections)
        await manager.process(order_created_event)

        # Rebuild a projection
        await manager.rebuild("order_summary")
        ```
    """

    def __init__(
        self,
        event_store: EventStoreProtocol | None = None,
        checkpoint_store: Any | None = None,
        *,
        allow_unsafe_sequence_cursors: bool = False,
    ):
        """Initialize the projection manager.

        Args:
            event_store: Event store for rebuilds
            checkpoint_store: Storage for checkpoints (dict or CheckpointStore)
            allow_unsafe_sequence_cursors: Accept known incomplete global cursors.
                This can silently omit events; it does not make them safe.
        """
        if type(allow_unsafe_sequence_cursors) is not bool:
            raise ValueError("allow_unsafe_sequence_cursors must be a boolean")
        self._allow_unsafe_sequence_cursors = allow_unsafe_sequence_cursors
        self._event_store = event_store
        self._checkpoint_store = checkpoint_store
        self._checkpoints: dict[str, ProjectionCheckpoint] = {}
        if isinstance(checkpoint_store, dict):
            self._checkpoints = checkpoint_store
        self._projections: dict[str, ProjectionProtocol] = {}
        self._sorted_names: list[str] = []
        self._active_operation = False
        self._active_rebuild_tasks: set[asyncio.Task[int]] = set()

    def _require_supported_cursor(self) -> None:
        if (
            self._event_store is not None
            and getattr(self._event_store, "sequence_cursor_commit_ordered", None)
            is False
            and not self._allow_unsafe_sequence_cursors
        ):
            raise ProjectionRebuildError(
                "Event store sequence cursor can skip events; "
                "set allow_unsafe_sequence_cursors=True only if event loss is acceptable"
            )

    def _require_idle(self) -> None:
        if self._active_operation or any(
            not task.done() for task in self._active_rebuild_tasks
        ):
            raise ProjectionBuildError(
                "Projection manager operation already in progress"
            )

    @contextlib.contextmanager
    def _operation(self) -> Iterator[None]:
        """Reject overlapping and reentrant operations in this manager instance."""
        self._require_idle()
        self._active_operation = True
        try:
            yield
        finally:
            self._active_operation = False

    def register(self, projection: ProjectionProtocol) -> None:
        """Register or replace a projection if the resulting local graph is acyclic."""
        self._require_idle()
        proposed = dict(self._projections)
        proposed[projection.name] = projection
        order = self._sort_graph(proposed)
        if projection.name in self._checkpoints:
            projection.restore_checkpoint(deepcopy(self._checkpoints[projection.name]))
        self._projections = proposed
        self._sorted_names = order

    @staticmethod
    def _sort_graph(projections: dict[str, ProjectionProtocol]) -> list[str]:
        """Topologically order local dependencies, rejecting local cycles."""
        return ProjectionManager._sort_dependencies(
            {
                name: tuple(projection.depends_on)
                for name, projection in projections.items()
            }
        )

    @staticmethod
    def _sort_dependencies(dependencies: dict[str, tuple[str, ...]]) -> list[str]:
        from collections import deque

        adj: dict[str, list[str]] = {name: [] for name in dependencies}
        in_degree: dict[str, int] = dict.fromkeys(dependencies, 0)
        for name, deps in dependencies.items():
            for dep in deps:
                if dep in adj:
                    adj[dep].append(name)
                    in_degree[name] += 1

        queue = deque(name for name, degree in in_degree.items() if degree == 0)
        order: list[str] = []
        while queue:
            name = queue.popleft()
            order.append(name)
            for dependent in adj[name]:
                in_degree[dependent] -= 1
                if in_degree[dependent] == 0:
                    queue.append(dependent)
        if len(order) != len(dependencies):
            raise ProjectionBuildError("Projection dependency graph contains a cycle")
        return order

    def unregister(self, name: str) -> bool:
        """Unregister a projection.

        Args:
            name: ProjectionProtocol name

        Returns:
            True if projection was unregistered
        """
        self._require_idle()
        if name in self._projections:
            proposed = dict(self._projections)
            del proposed[name]
            order = self._sort_graph(proposed)
            self._projections = proposed
            self._sorted_names = order
            return True
        return False

    def get(self, name: str) -> ProjectionProtocol | None:
        """Get a projection by name.

        Args:
            name: ProjectionProtocol name

        Returns:
            ProjectionProtocol if found
        """
        return self._projections.get(name)

    def get_all(self) -> list[ProjectionProtocol]:
        """Get all registered projections."""
        return list(self._projections.values())

    async def process(self, event: Event, position: int | None = None) -> list[str]:
        """Process one event; fail if any registered dependency is not ready.

        Dependencies are checked before handling or advancing an unhandled event.
        The caller must retry blocked events in order; this is not a durable queue.
        """
        with self._operation():
            return await self._process(event, position)

    async def _process(self, event: Event, position: int | None) -> list[str]:
        if position is not None and (type(position) is not int or position < 0):
            raise ValueError("position must be a non-negative integer or None")
        event_position = getattr(event, "sequence_number", None)
        if (
            position is not None
            and event_position is not None
            and (type(event_position) is not int or event_position != position)
        ):
            raise ValueError("event sequence number must match position")
        processed: list[str] = []
        errors = 0
        blocked = 0
        ready: set[str] = set()
        # Registrations and dependency declarations must agree for the whole call.
        projections = self._projections
        dependencies = {
            name: tuple(projection.depends_on)
            for name, projection in projections.items()
        }
        order = self._sort_dependencies(dependencies)

        for name in order:
            projection = projections[name]
            if projection.status in (ProjectionStatus.PAUSED, ProjectionStatus.ERROR):
                continue

            try:
                dependencies_satisfied = True
                for dep in dependencies[name]:
                    if dep in projections:
                        if dep not in ready:
                            dependencies_satisfied = False
                            break
                    else:
                        get_checkpoint = getattr(
                            self._checkpoint_store, "get_checkpoint", None
                        )
                        if position is None or not callable(get_checkpoint):
                            dependencies_satisfied = False
                            break
                        dep_pos = await get_checkpoint(dep)
                        if type(dep_pos) is not int or dep_pos < 0:
                            raise ValueError("Invalid dependency checkpoint")
                        if dep_pos < position:
                            dependencies_satisfied = False
                            break
                if not dependencies_satisfied:
                    blocked += 1
                    continue

                # Position zero is also the uninitialized checkpoint, so an
                # initial zero-position event must not be treated as a replay.
                if position is not None and (
                    position < projection.position
                    or (position > 0 and position == projection.position)
                ):
                    # A prior save may have failed after the position advanced.
                    # Re-publish the current checkpoint without reapplying.
                    await self._save_checkpoint(projection)
                    ready.add(name)
                    continue

                handles_event = projection.can_handle(event)
                if type(handles_event) is not bool:
                    raise TypeError("Projection can_handle must return a boolean")
                if handles_event:
                    await projection.apply(event)

                if position is not None:
                    projection.advance(position)
                    await self._save_checkpoint(projection)
                ready.add(name)
                if handles_event:
                    processed.append(name)

            except Exception as error:  # noqa: BLE001 — isolate projection failures
                projection.set_error(f"Projection failed ({safe_error_type(error)})")
                errors += 1

        if errors or blocked:
            raise ProjectionBuildError(
                f"Projection processing failed for {errors} projection(s); "
                f"{blocked} projection(s) blocked"
            ) from None

        return processed

    async def _save_checkpoint(self, projection: ProjectionProtocol) -> None:
        """Save projection checkpoint to local cache and/or CheckpointStore."""
        checkpoint = deepcopy(projection.checkpoint)

        if self._checkpoint_store and hasattr(
            self._checkpoint_store, "save_checkpoint"
        ):
            await self._checkpoint_store.save_checkpoint(
                projection.name,
                checkpoint.position,
            )
        self._checkpoints[projection.name] = checkpoint

    async def process_batch(
        self,
        events: list[tuple[Event, int]],
        parallel: bool = False,
    ) -> dict[str, int]:
        """Process a batch of events.

        Args:
            events: List of (event, position) tuples
            parallel: Whether to process projections in parallel

        Returns:
            Dict of projection name to count of events processed
        """
        with self._operation():
            # Reserved for future use; a batch is processed sequentially.
            _ = parallel
            counts: dict[str, int] = {}
            for event, position in tuple(events):
                processed = await self._process(event, position)
                for name in processed:
                    counts[name] = counts.get(name, 0) + 1
            return counts

    async def rebuild(
        self,
        name: str,
        from_position: int = 0,
        batch_size: int = 100,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> int:
        """Rebuild a projection from event history.

        Attempts a checkpoint save after every event. Handler effects and
        checkpoints are not atomic; a failed save or crash can require replay.
        Resume is safe only with an appropriate cursor and idempotent effects.

        Args:
            name: ProjectionProtocol name.
            from_position: Starting position (0 for full rebuild).
            batch_size: Events to process per batch.
            on_progress: Optional callback invoked after each event is applied.
                Receives ``(events_processed, current_position)`` so callers
                can log progress or update a UI indicator.  The callback is
                called synchronously in the event loop — keep it lightweight.

        Returns:
            Number of events processed

        Raises:
            ProjectionNotFoundError: If projection not found
            ProjectionRebuildError: If rebuild fails
        """
        with self._operation():
            return await self._rebuild(name, from_position, batch_size, on_progress)

    async def _rebuild(
        self,
        name: str,
        from_position: int,
        batch_size: int,
        on_progress: Callable[[int, int], None] | None = None,
        *,
        dependencies: tuple[str, ...] | None = None,
    ) -> int:
        if type(from_position) is not int or from_position < 0:
            raise ValueError("from_position must be a non-negative integer")
        if type(batch_size) is not int or batch_size < 1:
            raise ValueError("batch_size must be a positive integer")
        projection = self._projections.get(name)
        if not projection:
            raise ProjectionNotFoundError(name)

        if not self._event_store:
            raise ProjectionRebuildError(
                f"Rebuild failed for {name!r}: No event store configured"
            )
        self._require_supported_cursor()
        event_store = self._event_store
        if dependencies is None:
            graph = {
                key: tuple(item.depends_on) for key, item in self._projections.items()
            }
            self._sort_dependencies(graph)
            dependencies = graph[name]
        # Missing capabilities and failed local dependencies are known before
        # a full rebuild resets its existing read model.
        try:
            for dependency in dependencies:
                local = self._projections.get(dependency)
                if local is not None:
                    if local.status != ProjectionStatus.RUNNING:
                        raise ValueError("Projection dependency unavailable")
                elif not callable(
                    getattr(self._checkpoint_store, "get_checkpoint", None)
                ):
                    raise ValueError("Projection dependency unavailable")
        except Exception:  # noqa: BLE001 — dependency access may contain private data
            raise ProjectionRebuildError("Projection dependency unavailable") from None

        # Set rebuilding status
        projection.set_rebuilding()

        try:
            # Reset projection state if full rebuild
            if from_position == 0:
                await projection.reset()
                projection.checkpoint.position = 0
                await self._save_checkpoint(projection)

            count = 0
            last_seen = from_position
            async for event in cast("Any", event_store).stream_all(
                from_position=from_position,
                batch_size=batch_size,
            ):
                position = getattr(event, "sequence_number", None)
                if type(position) is not int or position <= last_seen:
                    raise ValueError("Event store returned an invalid stream position")
                last_seen = position
                if position <= projection.position:
                    continue
                for dependency in dependencies:
                    local = self._projections.get(dependency)
                    if local is not None:
                        dep_position = local.position
                        if local.status != ProjectionStatus.RUNNING:
                            raise ValueError("Projection dependency unavailable")
                    else:
                        dep_position = await cast(
                            "Any", self._checkpoint_store
                        ).get_checkpoint(dependency)
                    if type(dep_position) is not int or dep_position < position:
                        raise ValueError("Projection dependency not caught up")
                handles_event = projection.can_handle(event)
                if type(handles_event) is not bool:
                    raise TypeError("Projection can_handle must return a boolean")
                if handles_event:
                    await projection.apply(event)
                    count += 1

                # M-22: Advance position and save checkpoint after EACH event
                projection.advance(position)
                await self._save_checkpoint(projection)  # per-event checkpoint
                if on_progress is not None:
                    on_progress(count, position)

            # Restore status
            projection.resume()

            return count

        except asyncio.CancelledError:
            projection.set_error("Projection rebuild cancelled")
            raise
        except Exception as error:  # noqa: BLE001 — isolate rebuild failures
            error_type = safe_error_type(error)
            with contextlib.suppress(OSError, ValueError, TypeError):
                logger.error("Projection rebuild failed", error_type=error_type)
            projection.set_error(f"Projection rebuild failed ({error_type})")
            raise ProjectionRebuildError("Projection rebuild failed") from None

    async def resume_rebuild(self, name: str, batch_size: int = 100) -> int:
        """Resume a rebuild from the projection's last checkpoint (M-22).

        Continues from the projection's current in-memory position. This may
        differ from a durable checkpoint after a failed or ambiguous save.

        Args:
            name: ProjectionProtocol name
            batch_size: Events per batch

        Returns:
            Number of additional events processed
        """
        with self._operation():
            projection = self._projections.get(name)
            if not projection:
                raise ProjectionNotFoundError(name)
            last_position = projection.position
            logger.info("Resuming rebuild for %s from position %d", name, last_position)
            return await self._rebuild(name, last_position, batch_size)

    async def rebuild_all(
        self,
        from_position: int = 0,
        batch_size: int = 100,
        parallel: bool = False,
    ) -> dict[str, int]:
        """Rebuild all projections.

        M-22: ``parallel=True`` rebuilds independent projections concurrently.

        Args:
            from_position: Starting position
            batch_size: Batch size
            parallel: Rebuild projections concurrently (default: sequential)

        Returns:
            Dict of projection name to events processed
        """
        with self._operation():
            return await self._rebuild_all(from_position, batch_size, parallel)

    async def _rebuild_all(
        self, from_position: int, batch_size: int, parallel: bool
    ) -> dict[str, int]:
        if type(from_position) is not int or from_position < 0:
            raise ValueError("from_position must be a non-negative integer")
        if type(batch_size) is not int or batch_size < 1:
            raise ValueError("batch_size must be a positive integer")
        self._require_supported_cursor()
        graph = {
            name: tuple(projection.depends_on)
            for name, projection in self._projections.items()
        }
        order = self._sort_dependencies(graph)
        results: dict[str, int] = {}
        pending = set(order)
        while pending:
            level = [
                name
                for name in order
                if name in pending
                and all(dep not in pending for dep in graph[name] if dep in graph)
            ]
            runnable: list[str] = []
            for name in level:
                pending.remove(name)
                if any(results[dep] == -1 for dep in graph[name] if dep in graph):
                    results[name] = -1
                else:
                    runnable.append(name)
            if parallel:
                tasks: dict[str, asyncio.Task[int]] = {}
                try:
                    for name in runnable:
                        task = asyncio.create_task(
                            self._rebuild(
                                name,
                                from_position,
                                batch_size,
                                dependencies=graph[name],
                            )
                        )
                        tasks[name] = task
                        self._active_rebuild_tasks.add(task)
                        task.add_done_callback(self._active_rebuild_tasks.discard)
                    outcomes = await asyncio.gather(
                        *tasks.values(), return_exceptions=True
                    )
                    for name, outcome in zip(runnable, outcomes, strict=True):
                        if isinstance(outcome, asyncio.CancelledError):
                            raise outcome
                        results[name] = (
                            -1 if isinstance(outcome, BaseException) else outcome
                        )
                finally:
                    for task in tasks.values():
                        if not task.done() and not task.cancelling():
                            task.cancel()
                    await asyncio.gather(*tasks.values(), return_exceptions=True)
            else:
                for name in runnable:
                    try:
                        results[name] = await self._rebuild(
                            name, from_position, batch_size, dependencies=graph[name]
                        )
                    except (
                        ProjectionRebuildError,
                        ProjectionNotFoundError,
                        RuntimeError,
                    ):
                        results[name] = -1

        return results

    async def reset_all(self) -> None:
        """Reset all registered projections (M-16)."""
        with self._operation():
            for projection in self._projections.values():
                await projection.reset()
                projection.checkpoint.position = 0
                await self._save_checkpoint(projection)

    def pause(self, name: str) -> bool:
        """Pause a projection.

        Args:
            name: ProjectionProtocol name

        Returns:
            True if projection was paused
        """
        self._require_idle()
        projection = self._projections.get(name)
        if projection:
            projection.pause()
            return True
        return False

    def resume(self, name: str) -> bool:
        """Resume a projection.

        Args:
            name: ProjectionProtocol name

        Returns:
            True if projection was resumed
        """
        self._require_idle()
        projection = self._projections.get(name)
        if projection:
            projection.resume()
            return True
        return False

    def get_status(self, name: str) -> dict | None:
        """Get projection status.

        Args:
            name: ProjectionProtocol name

        Returns:
            Status dict or None
        """
        projection = self._projections.get(name)
        if not projection:
            return None

        return {
            "name": projection.name,
            "status": projection.status.value,
            "position": projection.position,
            "handles": [t.__name__ for t in projection.handles],
            "error": projection.error,
        }


__all__ = ["ProjectionManager"]
