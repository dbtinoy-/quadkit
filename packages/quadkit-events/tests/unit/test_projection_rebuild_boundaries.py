"""Rebuild failure, position, and task lifetime boundaries."""

import asyncio

import pytest

from quadkit.events.exceptions import ProjectionRebuildError
from quadkit.events.messages.event import Event
from quadkit.events.projections.base import ProjectionProtocol, ProjectionStatus
from quadkit.events.projections.manager import ProjectionManager


class Projection(ProjectionProtocol):
    def __init__(self, name, action=None):
        super().__init__()
        self._name = name
        self.action = action
        self.seen = []

    @property
    def name(self):
        return self._name

    @property
    def handles(self):
        return {Event}

    async def apply(self, event):
        if self.action:
            await self.action()
        self.seen.append(event.sequence_number)

    async def reset(self):
        self.seen.clear()


class Store:
    def __init__(self, positions):
        self.positions = positions

    async def stream_all(self, **kwargs):
        for position in self.positions:
            yield Event(sequence_number=position)


@pytest.mark.asyncio
@pytest.mark.parametrize("positions", [[1, 1], [2, 1], [1, None], [True]])
async def test_invalid_cursor_stops_before_bad_event(positions):
    manager = ProjectionManager(Store(positions))
    projection = Projection("projection")
    manager.register(projection)
    with pytest.raises(ProjectionRebuildError, match="Projection rebuild failed"):
        await manager.rebuild("projection")
    assert projection.status is ProjectionStatus.ERROR
    assert len(projection.seen) == len(positions) - 1
    assert projection.position == (positions[0] if len(positions) > 1 else 0)


@pytest.mark.asyncio
async def test_arbitrary_failure_is_redacted_and_marks_error():
    async def fail():
        raise OSError("private payload")

    manager = ProjectionManager(Store([1]))
    projection = Projection("private-name", fail)
    manager.register(projection)
    with pytest.raises(ProjectionRebuildError) as exc:
        await manager.rebuild("private-name")
    assert "private" not in str(exc.value)
    assert exc.value.__suppress_context__
    assert projection.error == "Projection rebuild failed (OSError)"
    assert projection.status is ProjectionStatus.ERROR


@pytest.mark.asyncio
async def test_parallel_parent_cancellation_joins_children():
    started = [asyncio.Event(), asyncio.Event()]
    finished = [asyncio.Event(), asyncio.Event()]

    def blocking(index):
        async def apply():
            started[index].set()
            try:
                await asyncio.Event().wait()
            finally:
                finished[index].set()

        return apply

    manager = ProjectionManager(Store([1]))
    projections = [Projection(str(i), blocking(i)) for i in range(2)]
    for projection in projections:
        manager.register(projection)
    task = asyncio.create_task(manager.rebuild_all(parallel=True))
    await asyncio.gather(*(event.wait() for event in started))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert all(event.is_set() for event in finished)
    assert all(p.status is ProjectionStatus.ERROR for p in projections)
    assert all(p.error == "Projection rebuild cancelled" for p in projections)


@pytest.mark.asyncio
@pytest.mark.parametrize(("position", "batch"), [(-1, 1), (True, 1), (0, 0), (0, True)])
async def test_invalid_rebuild_parameters_do_not_reset(position, batch):
    manager = ProjectionManager(Store([1]))
    projection = Projection("p")
    projection.advance(5)
    manager.register(projection)
    with pytest.raises(ValueError, match="must be"):
        await manager.rebuild("p", position, batch)
    assert projection.position == 5
    assert projection.status is ProjectionStatus.RUNNING


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel", [True, False])
async def test_rebuild_all_rejects_invalid_options_before_start(parallel):
    manager = ProjectionManager(Store([1]))
    projection = Projection("p")
    projection.advance(5)
    manager.register(projection)
    with pytest.raises(ValueError, match="batch_size"):
        await manager.rebuild_all(batch_size=0, parallel=parallel)
    assert projection.position == 5
    assert projection.status is ProjectionStatus.RUNNING


@pytest.mark.asyncio
async def test_parallel_cancel_does_not_recancel_child_cleanup():
    started, cleanup, release, finished = (asyncio.Event() for _ in range(4))

    async def apply():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleanup.set()
            await release.wait()
            finished.set()

    manager = ProjectionManager(Store([1]))
    manager.register(Projection("p", apply))
    task = asyncio.create_task(manager.rebuild_all(parallel=True))
    await started.wait()
    task.cancel()
    await cleanup.wait()
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished.is_set()
