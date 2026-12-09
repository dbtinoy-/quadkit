"""Local state-machine admission and awaited configuration boundaries."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.contracts.workflow import StateTransitionRecord
from quadkit.workflow.state import StateError, StateMachine
from quadkit.workflow.state.models import State, Transition


def machine(guard=None, on_exit=None, persistence=None):
    return StateMachine(
        [
            State(
                "idle", {"go": Transition("go", "done", guard=guard)}, on_exit=on_exit
            ),
            State("done"),
            State("other"),
        ],
        "idle",
        persistence=persistence,
        machine_id="id" if persistence is not None else None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [None, 1, 0, "true", [], object()])
async def test_guard_requires_boolean_before_persistence_or_hooks(value):
    store, hook = MagicMock(), AsyncMock()
    store.append_transition = AsyncMock(return_value=1)
    sm = machine(guard=AsyncMock(return_value=value), on_exit=hook, persistence=store)
    with pytest.raises(ValueError, match="guard must return a boolean"):
        await sm.transition("go")
    assert (sm.current_state, sm.version) == ("idle", 0)
    store.append_transition.assert_not_awaited()
    hook.assert_not_awaited()


@pytest.mark.asyncio
async def test_false_guard_refuses_without_hooks():
    sm = machine(guard=AsyncMock(return_value=False))
    with pytest.raises(StateError):
        await sm.transition("go")
    assert (sm.current_state, sm.version) == ("idle", 0)


@pytest.mark.asyncio
async def test_transition_excludes_other_transition_and_recovery():
    entered, release = asyncio.Event(), asyncio.Event()

    async def guard():
        entered.set()
        await release.wait()
        return True

    sm = machine(guard=guard)
    task = asyncio.create_task(sm.transition("go"))
    await asyncio.wait_for(entered.wait(), 2)
    with pytest.raises(RuntimeError, match="already in progress"):
        await sm.transition("go")
    with pytest.raises(RuntimeError, match="already in progress"):
        await sm.recover()
    release.set()
    assert await task == "done"
    assert (sm.current_state, sm.version) == ("done", 1)


@pytest.mark.asyncio
async def test_recovery_excludes_transition_and_other_recovery():
    entered, release = asyncio.Event(), asyncio.Event()
    store = MagicMock()

    async def load(identifier):
        entered.set()
        await release.wait()
        return [StateTransitionRecord("id", 1, "idle", "go", "done", 1.0)]

    store.load_transitions = AsyncMock(side_effect=load)
    sm = machine(persistence=store)
    task = asyncio.create_task(sm.recover())
    await asyncio.wait_for(entered.wait(), 2)
    with pytest.raises(RuntimeError, match="already in progress"):
        await sm.transition("go")
    with pytest.raises(RuntimeError, match="already in progress"):
        await sm.recover()
    release.set()
    assert await task == "done"
    store.append_transition.assert_not_called()


@pytest.mark.asyncio
async def test_transition_snapshot_stable_during_guard_and_persistence():
    entered, release = asyncio.Event(), asyncio.Event()
    before, after = AsyncMock(), AsyncMock()
    tr = Transition("go", "done")

    async def guard():
        entered.set()
        await release.wait()
        return True

    tr.guard = guard
    store = MagicMock()
    store.append_transition = AsyncMock(return_value=1)
    done = State("done", on_enter=before)
    sm = StateMachine(
        [State("idle", {"go": tr}), done, State("other")], "idle", store, "id"
    )
    task = asyncio.create_task(sm.transition("go"))
    await asyncio.wait_for(entered.wait(), 2)
    tr.target = "other"
    done.on_enter = after
    release.set()
    assert await task == "done"
    assert sm.current_state == "done"
    assert store.append_transition.await_args.kwargs["to_state"] == "done"
    before.assert_awaited_once()
    after.assert_not_awaited()


@pytest.mark.asyncio
async def test_reentrant_hook_rejected_and_cancellation_releases_admission():
    entered = asyncio.Event()
    sm = None

    async def hook():
        with pytest.raises(RuntimeError, match="already in progress"):
            await sm.recover()
        entered.set()
        await asyncio.Event().wait()

    sm = machine(on_exit=hook)
    task = asyncio.create_task(sm.transition("go"))
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await sm.recover() == "idle"
    assert sm.version == 0


@pytest.mark.asyncio
async def test_logger_failure_does_not_skip_hooks_or_change_recovery(monkeypatch):
    from quadkit.workflow.state import machine as module

    log = MagicMock()
    log.debug.side_effect = RuntimeError("secret")
    monkeypatch.setattr(module, "logger", log)
    hook = AsyncMock()
    store = MagicMock()
    store.append_transition = AsyncMock(return_value=1)
    store.load_transitions = AsyncMock(
        return_value=[StateTransitionRecord("id", 1, "idle", "go", "done", 1.0)]
    )
    sm = machine(on_exit=hook, persistence=store)
    assert await sm.transition("go") == "done"
    hook.assert_awaited_once()
    assert await sm.recover() == "done"
