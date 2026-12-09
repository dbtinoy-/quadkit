"""Projection handler discovery must not silently advance past failures."""

import pytest

from quadkit.events.exceptions import ProjectionBuildError, ProjectionRebuildError
from quadkit.events.messages.event import Event
from quadkit.events.projections.base import ProjectionProtocol, ProjectionStatus
from quadkit.events.projections.manager import ProjectionManager
from quadkit.events.stores.checkpoints import InMemoryCheckpointStore


class Projection(ProjectionProtocol):
    @property
    def name(self):
        return "projection"

    @property
    def handles(self):
        return {Event}

    async def reset(self):
        pass


@pytest.mark.asyncio
async def test_missing_declared_handler_fails_without_checkpoint():
    store = InMemoryCheckpointStore()
    manager = ProjectionManager(checkpoint_store=store)
    projection = Projection()
    manager.register(projection)
    with pytest.raises(ProjectionBuildError, match="processing failed"):
        await manager.process(Event(), 1)
    assert projection.position == 0
    assert projection.status == ProjectionStatus.ERROR
    assert await store.get_checkpoint("projection") == 0


@pytest.mark.asyncio
async def test_undeclared_event_is_still_ignored_in_direct_apply():
    class Other(Event):
        pass

    await Projection().apply(Other())


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["hook", "handler", "bad_bool", "no_method"])
async def test_discovery_errors_fail_without_checkpoint(failure):
    class Handler:
        def can_handle(self, event):
            if failure == "handler":
                raise ValueError("private")
            return "yes" if failure == "bad_bool" else True

        async def handle_event(self, event):
            pass

    class MissingMethod:
        def can_handle(self, event):
            return True

    class RegistryProjection(Projection):
        def _register_event_handlers(self):
            self.register_event_handler(
                MissingMethod() if failure == "no_method" else Handler()
            )
            if failure == "hook":
                raise TypeError("private")

    manager = ProjectionManager()
    projection = RegistryProjection()
    manager.register(projection)
    with pytest.raises(ProjectionBuildError, match="processing failed") as error:
        await manager.process(Event(), 1)
    assert "private" not in str(error.value)
    assert projection.position == 0
    assert projection.status == ProjectionStatus.ERROR
    if failure == "hook":
        assert projection._registered_event_handlers == []
        projection.resume()
        with pytest.raises(ProjectionBuildError, match="processing failed"):
            await manager.process(Event(), 1)
        assert projection._registered_event_handlers == []


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", [None, 0, 1, "yes"])
async def test_non_boolean_projection_can_handle_cannot_advance(decision):
    class Broken(Projection):
        def can_handle(self, event):
            return decision

    manager = ProjectionManager()
    projection = Broken()
    manager.register(projection)
    with pytest.raises(ProjectionBuildError, match="processing failed"):
        await manager.process(Event(), 1)
    assert projection.position == 0
    assert projection.status is ProjectionStatus.ERROR


@pytest.mark.asyncio
async def test_rebuild_rejects_non_boolean_can_handle():
    class Store:
        async def stream_all(self, **kwargs):
            yield Event(sequence_number=1)

    class Broken(Projection):
        def can_handle(self, event):
            return 0

    manager = ProjectionManager(event_store=Store())
    projection = Broken()
    manager.register(projection)
    with pytest.raises(ProjectionRebuildError, match="rebuild failed"):
        await manager.rebuild("projection")
    assert projection.position == 0
    assert projection.status is ProjectionStatus.ERROR


@pytest.mark.asyncio
@pytest.mark.parametrize("event_position", [2, True, "1"])
async def test_event_position_mismatch_rejected_before_effects(event_position):
    manager = ProjectionManager()
    projection = Projection()
    manager.register(projection)
    with pytest.raises(ValueError, match="sequence number must match"):
        await manager.process(Event(sequence_number=event_position), 1)
    assert projection.status == ProjectionStatus.RUNNING
    assert projection.position == 0


@pytest.mark.asyncio
async def test_declared_zero_event_is_handled_in_initial_state():
    from quadkit.events.projections.base import event_handler

    class ZeroProjection(Projection):
        def __init__(self):
            super().__init__()
            self.count = 0

        @event_handler(Event)
        async def on_event(self, event):
            self.count += 1

    manager = ProjectionManager()
    projection = ZeroProjection()
    manager.register(projection)
    assert await manager.process(Event(sequence_number=0), 0) == ["projection"]
    assert projection.count == 1
