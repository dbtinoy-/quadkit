"""Projection manager retains committed local checkpoints as snapshots."""

import pytest

from quadkit.events.exceptions import ProjectionBuildError
from quadkit.events.messages.event import Event
from quadkit.events.projections.base import ProjectionCheckpoint, ProjectionProtocol
from quadkit.events.projections.manager import ProjectionManager


class Projection(ProjectionProtocol):
    @property
    def name(self):
        return "p"

    @property
    def handles(self):
        return {Event}

    async def apply(self, event):
        pass

    async def reset(self):
        pass


@pytest.mark.asyncio
async def test_local_checkpoint_and_registered_projection_are_detached():
    checkpoints = {"p": ProjectionCheckpoint("p", 2, metadata={"nested": [1]})}
    manager = ProjectionManager(checkpoint_store=checkpoints)
    first = Projection()
    manager.register(first)
    first.checkpoint.metadata["nested"].append(2)
    first.advance(3)
    assert checkpoints["p"].position == 2
    assert checkpoints["p"].metadata == {"nested": [1]}
    await manager.process(Event(), 4)
    first.checkpoint.metadata["nested"].append(3)
    first.advance(7)
    assert checkpoints["p"].position == 4
    assert checkpoints["p"].metadata == {"nested": [1, 2]}
    replacement = Projection()
    manager.register(replacement)
    assert replacement.position == 4
    replacement.checkpoint.metadata["nested"].append(4)
    assert checkpoints["p"].metadata == {"nested": [1, 2]}


@pytest.mark.asyncio
async def test_failed_external_save_does_not_publish_local_checkpoint():
    class Store:
        fail = False

        async def save_checkpoint(self, name, position):
            if self.fail:
                raise OSError("private")

    store = Store()
    manager = ProjectionManager(checkpoint_store=store)
    first = Projection()
    manager.register(first)
    await manager.process(Event(), 1)
    store.fail = True
    with pytest.raises(ProjectionBuildError, match="processing failed"):
        await manager.process(Event(), 2)
    assert first.position == 2  # handler and in-memory advance are not rolled back
    replacement = Projection()
    manager.register(replacement)
    assert replacement.position == 1


@pytest.mark.asyncio
async def test_snapshot_failure_does_not_replace_prior_checkpoint():
    class NoCopy:
        def __deepcopy__(self, memo):
            raise ValueError("private")

    checkpoints = {}
    manager = ProjectionManager(checkpoint_store=checkpoints)
    projection = Projection()
    manager.register(projection)
    await manager.process(Event(), 1)
    projection.checkpoint.metadata["bad"] = NoCopy()
    with pytest.raises(ProjectionBuildError, match="processing failed"):
        await manager.process(Event(), 2)
    assert checkpoints["p"].position == 1
    assert checkpoints["p"].metadata == {}
    assert projection.position == 2
