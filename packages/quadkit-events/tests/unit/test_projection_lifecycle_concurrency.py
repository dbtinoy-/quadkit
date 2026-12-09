"""A manager rejects overlapping lifecycle work without blocking the loop."""

import asyncio

import pytest

from quadkit.events.exceptions import ProjectionBuildError
from quadkit.events.messages.event import Event
from quadkit.events.projections.base import ProjectionProtocol
from quadkit.events.projections.manager import ProjectionManager


class Projection(ProjectionProtocol):
    def __init__(self, action=None):
        super().__init__()
        self.action = action
        self.events = []

    @property
    def name(self):
        return "p"

    @property
    def handles(self):
        return {Event}

    async def apply(self, event):
        self.events.append(event.sequence_number)
        if self.action:
            await self.action()

    async def reset(self):
        self.events.clear()


class Store:
    async def stream_all(self, **kwargs):
        yield Event(sequence_number=1)


@pytest.mark.asyncio
async def test_process_blocks_concurrent_operations_and_control_mutations():
    entered, release = asyncio.Event(), asyncio.Event()

    async def action():
        entered.set()
        await release.wait()

    manager = ProjectionManager(Store())
    projection = Projection(action)
    manager.register(projection)
    task = asyncio.create_task(manager.process(Event(sequence_number=1), 1))
    await entered.wait()
    assert manager.get("p") is projection
    assert manager.get_status("p")["position"] == 0
    for call in (
        lambda: manager.process(Event(sequence_number=2), 2),
        lambda: manager.process_batch([(Event(sequence_number=2), 2)]),
        lambda: manager.rebuild("p"),
        lambda: manager.resume_rebuild("p"),
        manager.rebuild_all,
        manager.reset_all,
    ):
        with pytest.raises(ProjectionBuildError, match="operation already in progress"):
            await call()
    for call in (
        lambda: manager.register(Projection()),
        lambda: manager.unregister("p"),
        lambda: manager.pause("p"),
        lambda: manager.resume("p"),
    ):
        with pytest.raises(ProjectionBuildError, match="operation already in progress"):
            call()
    release.set()
    assert await task == ["p"]
    projection.action = None
    assert await manager.process(Event(sequence_number=2), 2) == ["p"]
    assert projection.events == [1, 2]
    assert projection.position == 2


@pytest.mark.asyncio
async def test_reentrant_handler_fails_immediately_and_guard_recovers():
    manager = ProjectionManager()

    async def reenter():
        await manager.process(Event(), 2)

    projection = Projection(reenter)
    manager.register(projection)
    with pytest.raises(ProjectionBuildError, match="processing failed"):
        await manager.process(Event(), 1)
    assert projection.position == 0
    projection.resume()
    projection.action = None
    assert await manager.process(Event(), 1) == ["p"]


@pytest.mark.asyncio
async def test_cancelled_processing_releases_guard_after_handler_cleanup():
    entered, cleanup, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def action():
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleanup.set()
            await release.wait()

    manager = ProjectionManager()
    projection = Projection(action)
    manager.register(projection)
    task = asyncio.create_task(manager.process(Event(), 1))
    await entered.wait()
    task.cancel()
    await cleanup.wait()
    with pytest.raises(ProjectionBuildError, match="operation already in progress"):
        await manager.reset_all()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    projection.action = None
    assert await manager.process(Event(), 1) == ["p"]


@pytest.mark.asyncio
async def test_process_batch_reserves_manager_across_events():
    entered, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def action():
        nonlocal calls
        calls += 1
        if calls == 2:
            entered.set()
            await release.wait()

    manager = ProjectionManager()
    manager.register(Projection(action))
    task = asyncio.create_task(manager.process_batch([(Event(), 1), (Event(), 2)]))
    await entered.wait()
    with pytest.raises(ProjectionBuildError, match="operation already in progress"):
        await manager.process(Event(), 3)
    release.set()
    assert await task == {"p": 2}


@pytest.mark.asyncio
async def test_parallel_rebuild_child_cleanup_keeps_manager_busy():
    entered, cleanup, release, finished = (asyncio.Event() for _ in range(4))

    async def action():
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleanup.set()
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    continue
            finished.set()
            raise

    manager = ProjectionManager(Store())
    manager.register(Projection(action))
    task = asyncio.create_task(manager.rebuild_all(parallel=True))
    await entered.wait()
    task.cancel()
    await cleanup.wait()
    task.cancel()
    with pytest.raises(ProjectionBuildError, match="operation already in progress"):
        await manager.reset_all()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished.is_set()
    await manager.reset_all()


@pytest.mark.asyncio
async def test_process_batch_snapshots_event_sequence_before_first_await():
    entered, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def action():
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            await release.wait()

    manager = ProjectionManager()
    projection = Projection(action)
    manager.register(projection)
    batch = [(Event(sequence_number=1), 1), (Event(sequence_number=2), 2)]
    task = asyncio.create_task(manager.process_batch(batch))
    await entered.wait()
    batch.clear()
    release.set()
    assert await task == {"p": 2}
    assert projection.events == [1, 2]
