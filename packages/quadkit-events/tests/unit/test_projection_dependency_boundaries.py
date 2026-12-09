"""Per-call projection dependencies must be satisfied before progress."""

import asyncio

import pytest

from quadkit.events.exceptions import ProjectionBuildError
from quadkit.events.messages.event import Event
from quadkit.events.projections.base import ProjectionProtocol, ProjectionStatus
from quadkit.events.projections.manager import ProjectionManager
from quadkit.events.stores.checkpoints import InMemoryCheckpointStore


class Projection(ProjectionProtocol):
    def __init__(self, name, deps=(), *, handles=True, action=None):
        super().__init__()
        self._name = name
        self.deps = list(deps)
        self.handles_event = handles
        self.action = action
        self.calls = 0

    @property
    def name(self):
        return self._name

    @property
    def depends_on(self):
        return self.deps

    @property
    def handles(self):
        return {Event} if self.handles_event else set()

    async def apply(self, event):
        self.calls += 1
        if self.action:
            await self.action()

    async def reset(self):
        self.calls = 0


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["paused", "error", "apply", "checkpoint"])
async def test_failed_or_paused_parent_blocks_descendants_but_not_independents(failure):
    class Store:
        async def save_checkpoint(self, name, position):
            if failure == "checkpoint" and name == "parent":
                raise OSError("private")

    async def maybe_fail():
        if failure == "apply":
            raise RuntimeError("private")

    manager = ProjectionManager(checkpoint_store=Store())
    parent = Projection("parent", action=maybe_fail)
    child = Projection("child", ["parent"], handles=False)
    grandchild = Projection("grandchild", ["child"])
    independent = Projection("independent")
    for projection in (grandchild, child, parent, independent):
        manager.register(projection)
    if failure == "paused":
        parent.pause()
    elif failure == "error":
        parent.set_error("previous")
    with pytest.raises(ProjectionBuildError, match=r"2 projection\(s\) blocked") as exc:
        await manager.process(Event(), 1)
    assert "private" not in str(exc.value)
    assert child.position == grandchild.position == 0
    assert child.calls == grandchild.calls == 0
    assert independent.calls == 1
    assert independent.position == 1
    assert child.status is ProjectionStatus.RUNNING


@pytest.mark.asyncio
async def test_unhandled_parent_still_satisfies_local_dependency_after_checkpoint():
    manager = ProjectionManager()
    parent = Projection("parent", handles=False)
    child = Projection("child", ["parent"])
    manager.register(child)
    manager.register(parent)
    assert await manager.process(Event(), 1) == ["child"]
    assert parent.position == child.position == 1
    assert parent.calls == 0
    assert child.calls == 1


@pytest.mark.asyncio
async def test_external_dependency_required_before_unhandled_checkpoint_and_retry():
    store = InMemoryCheckpointStore()
    manager = ProjectionManager(checkpoint_store=store)
    projection = Projection("child", ["external"], handles=False)
    manager.register(projection)
    with pytest.raises(ProjectionBuildError, match="1 projection\\(s\\) blocked"):
        await manager.process(Event(), 4)
    assert projection.position == 0
    assert await store.get_checkpoint("child") == 0
    await store.save_checkpoint("external", 4)
    assert await manager.process(Event(), 4) == []
    assert projection.position == 4
    assert await store.get_checkpoint("child") == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("with_store", [True, False])
@pytest.mark.parametrize("position", [None, 1])
async def test_unverifiable_external_dependency_fails_closed(with_store, position):
    store = {} if with_store else None
    manager = ProjectionManager(checkpoint_store=store)
    projection = Projection("child", ["external"])
    manager.register(projection)
    with pytest.raises(ProjectionBuildError, match="blocked"):
        await manager.process(Event(), position)
    assert projection.calls == 0
    assert projection.position == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [None, True, -1, "1", 1.0])
async def test_malformed_external_checkpoint_is_an_error(result):
    class Store:
        async def get_checkpoint(self, name):
            return result

    manager = ProjectionManager(checkpoint_store=Store())
    projection = Projection("child", ["external"])
    manager.register(projection)
    with pytest.raises(ProjectionBuildError, match="1 projection\\(s\\)"):
        await manager.process(Event(), 1)
    assert projection.calls == 0
    assert projection.status is ProjectionStatus.ERROR
    assert projection.error == "Projection failed (ValueError)"


@pytest.mark.asyncio
async def test_dependency_snapshot_and_newly_mutated_graph_are_resorted():
    entered, release = asyncio.Event(), asyncio.Event()

    async def wait():
        entered.set()
        await release.wait()

    manager = ProjectionManager()
    first = Projection("first", action=wait)
    second = Projection("second")
    manager.register(first)
    manager.register(second)
    task = asyncio.create_task(manager.process(Event(), 1))
    await entered.wait()
    second.deps.append("missing")
    release.set()
    assert await task == ["first", "second"]
    with pytest.raises(ProjectionBuildError, match="blocked"):
        await manager.process(Event(), 2)
    assert second.position == 1
    second.deps[:] = ["first"]
    first.deps[:] = ["second"]
    with pytest.raises(ProjectionBuildError, match="cycle"):
        await manager.process(Event(), 3)
    assert first.position == 2
    assert second.position == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("position", [-1, True, 1.0, "1"])
async def test_invalid_position_rejected_before_effects(position):
    manager = ProjectionManager()
    projection = Projection("p")
    manager.register(projection)
    with pytest.raises(ValueError, match="non-negative integer"):
        await manager.process(Event(), position)
    assert projection.calls == 0


@pytest.mark.asyncio
async def test_restored_parent_allows_retry_without_advancing_blocked_child():
    manager = ProjectionManager()
    parent = Projection("parent")
    child = Projection("child", ["parent"])
    manager.register(parent)
    manager.register(child)
    parent.pause()
    with pytest.raises(ProjectionBuildError, match="blocked"):
        await manager.process(Event(), 1)
    assert child.position == 0
    parent.resume()
    assert await manager.process(Event(), 1) == ["parent", "child"]
    assert parent.position == child.position == 1


@pytest.mark.asyncio
async def test_external_checkpoint_error_is_redacted_and_independent_continues():
    class Store:
        async def get_checkpoint(self, name):
            raise OSError("private endpoint")

        async def save_checkpoint(self, name, position):
            return None

    manager = ProjectionManager(checkpoint_store=Store())
    blocked = Projection("blocked", ["external"])
    independent = Projection("independent")
    manager.register(blocked)
    manager.register(independent)
    with pytest.raises(ProjectionBuildError) as error:
        await manager.process(Event(), 1)
    assert "private" not in str(error.value)
    assert blocked.status is ProjectionStatus.ERROR
    assert blocked.error == "Projection failed (OSError)"
    assert independent.calls == 1


@pytest.mark.asyncio
async def test_changed_dependency_order_is_resorted_before_processing():
    observed = []

    async def note_first():
        observed.append("first")

    async def note_second():
        observed.append("second")

    manager = ProjectionManager()
    first = Projection("first", action=note_first)
    second = Projection("second", action=note_second)
    manager.register(first)
    manager.register(second)
    first.deps.append("second")
    assert await manager.process(Event()) == ["second", "first"]
    assert observed == ["second", "first"]


@pytest.mark.asyncio
async def test_old_or_duplicate_position_does_not_reapply_or_rewind_checkpoint():
    store = InMemoryCheckpointStore()
    manager = ProjectionManager(checkpoint_store=store)
    parent = Projection("parent")
    child = Projection("child", ["parent"])
    manager.register(parent)
    manager.register(child)
    assert await manager.process(Event(), 3) == ["parent", "child"]
    assert await manager.process(Event(), 1) == []
    assert await manager.process(Event(), 3) == []
    assert parent.calls == child.calls == 1
    assert parent.position == child.position == 3
    assert await store.get_checkpoint("parent") == 3
    assert await store.get_checkpoint("child") == 3


@pytest.mark.asyncio
async def test_initial_zero_position_event_can_be_applied():
    manager = ProjectionManager()
    projection = Projection("p")
    manager.register(projection)
    assert await manager.process(Event(), 0) == ["p"]
    assert projection.calls == 1


@pytest.mark.asyncio
async def test_retry_after_checkpoint_failure_republishes_without_reapplying():
    class Store(InMemoryCheckpointStore):
        fail_once = True

        async def save_checkpoint(self, name, position):
            if self.fail_once:
                self.fail_once = False
                raise OSError("failed")
            await super().save_checkpoint(name, position)

    store = Store()
    manager = ProjectionManager(checkpoint_store=store)
    projection = Projection("p")
    manager.register(projection)
    with pytest.raises(ProjectionBuildError, match="processing failed"):
        await manager.process(Event(), 1)
    assert projection.calls == 1
    assert projection.position == 1
    assert await store.get_checkpoint("p") == 0
    projection.resume()
    assert await manager.process(Event(), 1) == []
    assert projection.calls == 1
    assert await store.get_checkpoint("p") == 1
