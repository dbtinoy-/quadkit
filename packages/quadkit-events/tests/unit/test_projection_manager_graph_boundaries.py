"""Projection graph registration and error reporting boundaries."""

from __future__ import annotations

import asyncio

import pytest

from quadkit.events.exceptions import ProjectionBuildError
from quadkit.events.messages.event import Event
from quadkit.events.projections.base import ProjectionProtocol, ProjectionStatus
from quadkit.events.projections.manager import ProjectionManager


class Projection(ProjectionProtocol):
    def __init__(self, name, depends=(), action=None):
        super().__init__()
        self._name = name
        self._depends = list(depends)
        self.action = action
        self.calls = 0

    @property
    def name(self):
        return self._name

    @property
    def depends_on(self):
        return self._depends

    @property
    def handles(self):
        return {Event}

    async def apply(self, event):
        self.calls += 1
        if self.action is not None:
            await self.action()

    async def reset(self):
        self.calls = 0


@pytest.mark.asyncio
async def test_unregister_removes_name_from_future_processing():
    manager = ProjectionManager()
    first, second = Projection("first"), Projection("second")
    manager.register(first)
    manager.register(second)
    assert manager.unregister("first")
    assert not manager.unregister("first")
    assert await manager.process(Event(), 1) == ["second"]
    assert first.calls == 0
    assert second.calls == 1


@pytest.mark.asyncio
async def test_cycle_registration_is_atomic_for_new_and_replacement():
    manager = ProjectionManager()
    a = Projection("a", ["b"])
    b = Projection("b")
    manager.register(a)
    manager.register(b)
    with pytest.raises(ProjectionBuildError, match="cycle"):
        manager.register(Projection("b", ["a"]))
    assert manager.get("b") is b
    assert await manager.process(Event(), 1) == ["b", "a"]
    with pytest.raises(ProjectionBuildError, match="cycle"):
        manager.register(Projection("c", ["c"]))
    assert manager.get("c") is None
    assert await manager.process(Event(), 2) == ["b", "a"]


@pytest.mark.asyncio
async def test_multiple_failures_are_reported_and_redacted():
    async def fails():
        raise LookupError("secret customer value")

    manager = ProjectionManager()
    first, second, healthy = (
        Projection("first", action=fails),
        Projection("second", action=fails),
        Projection("healthy"),
    )
    for projection in (first, second, healthy):
        manager.register(projection)
    with pytest.raises(ProjectionBuildError, match=r"2 projection\(s\)") as error:
        await manager.process(Event(), 1)
    assert "secret customer" not in str(error.value)
    assert first.status == second.status == ProjectionStatus.ERROR
    assert first.error == second.error == "Projection failed (LookupError)"
    assert healthy.calls == 1
    assert healthy.position == 1


@pytest.mark.asyncio
async def test_unregister_is_rejected_during_processing():
    entered, release = asyncio.Event(), asyncio.Event()

    async def wait():
        entered.set()
        await release.wait()

    manager = ProjectionManager()
    first, second = Projection("first", action=wait), Projection("second")
    manager.register(first)
    manager.register(second)
    task = asyncio.create_task(manager.process(Event(), 1))
    await entered.wait()
    with pytest.raises(ProjectionBuildError, match="operation already in progress"):
        manager.unregister("second")
    release.set()
    assert await task == ["first", "second"]
    assert manager.unregister("second")
    assert await manager.process(Event(), 2) == ["first"]


@pytest.mark.asyncio
async def test_checkpoint_error_on_unhandled_event_is_reported():
    class Skips(Projection):
        @property
        def handles(self):
            return set()

    class FailingStore:
        async def save_checkpoint(self, name, position):
            raise OSError("private database url")

    manager = ProjectionManager(checkpoint_store=FailingStore())
    skipped = Skips("skipped")
    manager.register(skipped)
    with pytest.raises(ProjectionBuildError, match="processing failed") as error:
        await manager.process(Event(), 1)
    assert "private" not in str(error.value)
    assert skipped.status is ProjectionStatus.ERROR
    assert skipped.error == "Projection failed (OSError)"
    # Advance can precede a failed checkpoint save; this is not rollback.
    assert skipped.position == 1


@pytest.mark.asyncio
async def test_parent_cancellation_is_not_marked_projection_error():
    entered = asyncio.Event()

    async def block():
        entered.set()
        await asyncio.Event().wait()

    manager = ProjectionManager()
    projection = Projection("p", action=block)
    manager.register(projection)
    task = asyncio.create_task(manager.process(Event(), 1))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert projection.status is ProjectionStatus.RUNNING
