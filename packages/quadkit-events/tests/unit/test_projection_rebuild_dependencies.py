"""Rebuilds coordinate local dependencies and check external progress."""

import asyncio

import pytest

from quadkit.events.exceptions import ProjectionBuildError, ProjectionRebuildError
from quadkit.events.messages.event import Event
from quadkit.events.projections.base import ProjectionProtocol, ProjectionStatus
from quadkit.events.projections.manager import ProjectionManager


class Store:
    async def stream_all(self, **kwargs):
        for pos in (1, 2):
            if pos > kwargs["from_position"]:
                yield Event(sequence_number=pos)


class Projection(ProjectionProtocol):
    def __init__(self, name, deps=(), action=None):
        super().__init__()
        self._name, self.deps, self.action = name, list(deps), action
        self.seen, self.resets = [], 0

    @property
    def name(self):
        return self._name

    @property
    def handles(self):
        return {Event}

    @property
    def depends_on(self):
        return self.deps

    async def apply(self, event):
        if self.action:
            await self.action(event)
        self.seen.append(event.sequence_number)

    async def reset(self):
        self.resets += 1
        self.seen.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel", [False, True])
async def test_rebuilds_in_dependency_order_despite_registration_order(parallel):
    manager = ProjectionManager(Store())
    root = Projection("root")

    async def verify(event):
        assert root.status is ProjectionStatus.RUNNING
        assert root.position >= event.sequence_number

    child = Projection("child", ("root",), verify)
    manager.register(child)
    manager.register(root)
    assert await manager.rebuild_all(parallel=parallel) == {"root": 2, "child": 2}
    assert child.seen == [1, 2]


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel", [False, True])
async def test_failed_ancestors_block_without_reset_but_independent_run(parallel):
    async def fail(event):
        raise RuntimeError("private")

    manager = ProjectionManager(Store())
    root = Projection("root", action=fail)
    child = Projection("child", ("root",))
    leaf = Projection("leaf", ("child",))
    other = Projection("other")
    for p in (leaf, child, root, other):
        manager.register(p)
    assert await manager.rebuild_all(parallel=parallel) == {
        "root": -1,
        "other": 2,
        "child": -1,
        "leaf": -1,
    }
    assert child.resets == leaf.resets == 0
    assert other.seen == [1, 2]


@pytest.mark.asyncio
async def test_parallel_independent_branches_overlap():
    entered = [asyncio.Event(), asyncio.Event()]
    release = asyncio.Event()

    def action(i):
        async def wait(event):
            entered[i].set()
            await release.wait()

        return wait

    manager = ProjectionManager(Store())
    for i in range(2):
        manager.register(Projection(str(i), action=action(i)))
    task = asyncio.create_task(manager.rebuild_all(parallel=True))
    try:
        await asyncio.wait_for(asyncio.gather(*(e.wait() for e in entered)), 2)
    finally:
        release.set()
        await task


@pytest.mark.asyncio
async def test_mutated_cycle_fails_before_reset():
    manager = ProjectionManager(Store())
    a, b = Projection("a"), Projection("b", ("a",))
    manager.register(a)
    manager.register(b)
    a.deps.append("b")
    with pytest.raises(ProjectionBuildError, match="cycle"):
        await manager.rebuild_all()
    with pytest.raises(ProjectionBuildError, match="cycle"):
        await manager.rebuild("a")
    assert a.resets == b.resets == 0


@pytest.mark.asyncio
async def test_single_rebuild_checks_local_position_and_status():
    manager = ProjectionManager(Store())
    root, child = Projection("root"), Projection("child", ("root",))
    manager.register(root)
    manager.register(child)
    root.pause()
    with pytest.raises(ProjectionRebuildError):
        await manager.rebuild("child")
    assert child.resets == 0
    root.resume()
    root.advance(1)
    with pytest.raises(ProjectionRebuildError):
        await manager.rebuild("child")
    assert child.seen == [1]
    assert child.position == 1
    assert child.status is ProjectionStatus.ERROR


class Checkpoints:
    def __init__(self, external):
        self.external = external
        self.saves = []

    async def get_checkpoint(self, name):
        return self.external

    async def save_checkpoint(self, name, position):
        self.saves.append((name, position))


@pytest.mark.asyncio
@pytest.mark.parametrize("position", [None, True, -1, 1])
async def test_external_checkpoint_must_cover_each_event(position):
    checkpoints = Checkpoints(position)
    manager = ProjectionManager(Store(), checkpoints)
    child = Projection("child", ("external",))
    manager.register(child)
    with pytest.raises(ProjectionRebuildError):
        await manager.rebuild("child")
    assert child.position == (1 if type(position) is int and position == 1 else 0)
    assert checkpoints.saves[0] == ("child", 0)


@pytest.mark.asyncio
async def test_missing_external_checkpoint_support_fails_before_reset():
    manager = ProjectionManager(Store())
    child = Projection("child", ("external",))
    manager.register(child)
    with pytest.raises(ProjectionRebuildError):
        await manager.rebuild("child")
    assert child.resets == 0


@pytest.mark.asyncio
async def test_reset_zero_checkpoint_is_published_even_for_empty_history():
    class EmptyStore:
        async def stream_all(self, **kwargs):
            if False:
                yield

    checkpoints = Checkpoints(2)
    manager = ProjectionManager(EmptyStore(), checkpoints)
    p = Projection("p")
    p.advance(8)
    manager.register(p)
    assert await manager.rebuild("p") == 0
    assert checkpoints.saves == [("p", 0)]
    assert manager._checkpoints["p"].position == 0


@pytest.mark.asyncio
async def test_external_checkpoint_covers_full_rebuild():
    checkpoints = Checkpoints(2)
    manager = ProjectionManager(Store(), checkpoints)
    child = Projection("child", ("external",))
    manager.register(child)
    assert await manager.rebuild("child") == 2
    assert checkpoints.saves == [("child", 0), ("child", 1), ("child", 2)]


@pytest.mark.asyncio
async def test_reset_save_failure_stops_replay_and_blocks_dependents():
    class FailingCheckpoints(Checkpoints):
        async def save_checkpoint(self, name, position):
            raise RuntimeError("private")

    manager = ProjectionManager(Store(), FailingCheckpoints(2))
    root, child = Projection("root"), Projection("child", ("root",))
    manager.register(root)
    manager.register(child)
    assert await manager.rebuild_all() == {"root": -1, "child": -1}
    assert root.status is ProjectionStatus.ERROR
    assert root.seen == []
    assert child.resets == 0


@pytest.mark.asyncio
async def test_dependency_declarations_are_snapshotted_for_rebuild():
    manager = ProjectionManager(Store())
    root = Projection("root")
    child = Projection("child", ("root",))

    async def mutate(event):
        child.deps[:] = ["new-external-dependency"]

    root.action = mutate
    manager.register(child)
    manager.register(root)
    assert await manager.rebuild_all() == {"root": 2, "child": 2}
    assert child.seen == [1, 2]


@pytest.mark.asyncio
async def test_external_checkpoint_exception_is_redacted():
    class Broken(Checkpoints):
        async def get_checkpoint(self, name):
            raise RuntimeError("private checkpoint details")

    manager = ProjectionManager(Store(), Broken(0))
    p = Projection("p", ("external",))
    manager.register(p)
    with pytest.raises(ProjectionRebuildError) as exc:
        await manager.rebuild("p")
    assert "private" not in str(exc.value)
    assert exc.value.__suppress_context__
    assert p.status is ProjectionStatus.ERROR
