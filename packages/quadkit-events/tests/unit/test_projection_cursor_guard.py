"""Projection rebuild must not reset state for known incomplete cursors."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.events.exceptions import ProjectionRebuildError
from quadkit.events.messages.event import Event
from quadkit.events.projections.base import ProjectionProtocol, ProjectionStatus
from quadkit.events.projections.manager import ProjectionManager
from quadkit.events.stores import PostgresEventStore, PostgresEventStoreConfig
from quadkit.events.stores.memory import InMemoryEventStore
from quadkit.events.stores.outbox import OutboxEventStore
from quadkit.events.stores.redis import RedisEventStore
from quadkit.events.stores.streaming import StreamingEventStore


class Projection(ProjectionProtocol):
    def __init__(self):
        super().__init__()
        self.applied = []
        self.resets = 0

    @property
    def name(self):
        return "p"

    @property
    def handles(self):
        return {Event}

    async def apply(self, event):
        self.applied.append(event.sequence_number)

    async def reset(self):
        self.resets += 1
        self.applied.clear()


def unsafe_store(kind):
    pg = PostgresEventStore(PostgresEventStoreConfig(), MagicMock())
    if kind == "postgres":
        return pg
    if kind == "redis":
        return RedisEventStore(MagicMock())
    if kind == "outbox":
        return OutboxEventStore(pg)
    if kind == "stream":
        return StreamingEventStore(pg)
    return StreamingEventStore(OutboxEventStore(pg))


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["postgres", "redis", "outbox", "stream", "nested"])
@pytest.mark.parametrize("operation", ["rebuild", "resume", "all", "parallel"])
async def test_unsafe_cursors_fail_before_reset_checkpoint_and_io(kind, operation):
    store = unsafe_store(kind)
    checkpoints = MagicMock()
    checkpoints.save_checkpoint = AsyncMock()
    manager = ProjectionManager(store, checkpoints)
    projection = Projection()
    projection.applied.append(42)
    projection.advance(5)
    manager.register(projection)
    if operation == "rebuild":
        work = manager.rebuild("p")
    elif operation == "resume":
        work = manager.resume_rebuild("p")
    else:
        work = manager.rebuild_all(parallel=operation == "parallel")
    with pytest.raises(ProjectionRebuildError, match="skip events"):
        await work
    assert projection.resets == 0
    assert projection.applied == [42]
    assert projection.position == 5
    assert projection.status is ProjectionStatus.RUNNING
    checkpoints.save_checkpoint.assert_not_awaited()
    assert not manager._active_rebuild_tasks


@pytest.mark.asyncio
async def test_store_marker_is_checked_again_at_rebuild_time():
    manager = ProjectionManager(InMemoryEventStore())
    projection = Projection()
    manager.register(projection)
    manager._event_store = unsafe_store("postgres")
    with pytest.raises(ProjectionRebuildError, match="skip events"):
        await manager.rebuild("p")
    assert projection.resets == 0


@pytest.mark.asyncio
async def test_explicit_opt_in_permits_known_unsafe_rebuild_without_claiming_safety():
    class Unsafe(InMemoryEventStore):
        sequence_cursor_commit_ordered = False

    store = Unsafe()
    await store.append("a", [Event()])
    manager = ProjectionManager(store, allow_unsafe_sequence_cursors=True)
    projection = Projection()
    manager.register(projection)
    assert await manager.rebuild("p") == 1
    assert projection.applied == [1]


@pytest.mark.parametrize("value", [None, 0, 1, "true", [], object()])
def test_opt_in_requires_exact_boolean(value):
    with pytest.raises(ValueError, match="allow_unsafe_sequence_cursors"):
        ProjectionManager(allow_unsafe_sequence_cursors=value)


@pytest.mark.asyncio
async def test_rebuild_uses_checked_store_even_if_manager_store_changes_during_reset():
    import asyncio

    entered, release = asyncio.Event(), asyncio.Event()

    class PausedProjection(Projection):
        async def reset(self):
            entered.set()
            await release.wait()
            await super().reset()

    safe = InMemoryEventStore()
    await safe.append("stream", [Event()])
    manager = ProjectionManager(safe)
    projection = PausedProjection()
    manager.register(projection)
    task = asyncio.create_task(manager.rebuild("p"))
    await asyncio.wait_for(entered.wait(), 2)
    manager._event_store = unsafe_store("postgres")
    release.set()
    assert await task == 1
    assert projection.applied == [1]
    with pytest.raises(ProjectionRebuildError, match="skip events"):
        await manager.resume_rebuild("p")
