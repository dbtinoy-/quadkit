"""Manually resume only confirmed sequential completed-prefix boundaries."""

# ruff: noqa: D103

import asyncio
from copy import deepcopy
from datetime import UTC, datetime

import pytest

from quadkit.events.exceptions import EventStoreError
from quadkit.events.sagas import (
    SagaBase,
    SagaManagerProtocol,
    SagaRecord,
    SagaStatus,
    SagaStepRecord,
    SagaStepResult,
    SagaStepStatus,
    saga_step,
)
from quadkit.events.sagas.store import InMemorySagaStore

pytestmark = pytest.mark.asyncio
FLAGS = {
    "confirm_fenced": True,
    "confirm_compatible": True,
    "confirm_reconciled": True,
    "confirm_context": True,
}


def make_saga(calls, fail=False, wait=None):
    class Saga(SagaBase):
        name = "s"

        @saga_step("first", max_retries=0)
        async def a(self, ctx):
            calls.append("first")
            return SagaStepResult.Ok({"ticket": 17})

        @saga_step("first", compensation=True)
        async def b(self, ctx):
            calls.append(("undo-first", deepcopy(ctx.step_results)))
            return SagaStepResult.Ok()

        @saga_step("second", max_retries=0)
        async def c(self, ctx):
            calls.append(
                (
                    "second",
                    deepcopy(ctx.data),
                    deepcopy(ctx.step_results),
                    deepcopy(ctx.metadata),
                )
            )
            if wait:
                wait[0].set()
                await wait[1].wait()
            return (
                SagaStepResult.fail("failure")
                if fail
                else SagaStepResult.Ok({"second": True})
            )

        @saga_step("second", compensation=True)
        async def d(self, ctx):
            calls.append("undo-second")
            return SagaStepResult.Ok()

    return Saga


def completed(name, output=None):
    now = datetime.now(UTC)
    return SagaStepRecord(
        name, SagaStepStatus.COMPLETED, now, now, output or {}, None, 1
    )


async def snapshot(store, *, names=("first",), kind="sequential", version="v1"):
    record = SagaRecord(
        "id",
        "s",
        status=SagaStatus.RUNNING,
        data={"original": [1]},
        runner_kind=kind,
        definition_version=version,
    )
    record.steps = {
        name: completed(name, {"ticket": 17} if name == "first" else {})
        for name in names
    }
    assert await store.create(record)
    return await store.load("id")


def manager(store, calls, **kwargs):
    r = SagaManagerProtocol(store)
    r.register(make_saga(calls, **kwargs), version="v1")
    return r


async def test_resumes_remaining_step_and_reconstructs_documented_context():
    store = InMemorySagaStore()
    old = await snapshot(store)
    calls = []
    r = manager(store, calls)
    await r.recover_completed_prefix(old, **FLAGS)
    assert calls == [("second", {"original": [1]}, {"first": {"ticket": 17}}, {})]
    final = await store.load("id")
    assert final.status is SagaStatus.COMPLETED
    assert final.steps["first"].output == {"ticket": 17}
    assert final.steps["second"].status is SagaStepStatus.COMPLETED
    assert old.status is SagaStatus.RUNNING
    assert set(old.steps) == {"first"}
    with pytest.raises(EventStoreError, match="checkpoint did not match"):
        await r.recover_completed_prefix(old, **FLAGS)
    await r.close()


async def test_failure_compensates_original_prefix_including_reconstructed_results():
    store = InMemorySagaStore()
    old = await snapshot(store)
    calls = []
    r = manager(store, calls, fail=True)
    await r.recover_completed_prefix(old, **FLAGS)
    assert calls == [
        ("second", {"original": [1]}, {"first": {"ticket": 17}}, {}),
        ("undo-first", {"first": {"ticket": 17}}),
    ]
    saved = await store.load("id")
    assert saved.status is SagaStatus.COMPENSATED
    assert saved.steps["first"].status is SagaStepStatus.COMPENSATED
    assert saved.steps["second"].status is SagaStepStatus.FAILED
    await r.close()


async def test_completed_entire_plan_only_finalizes_without_actions():
    store = InMemorySagaStore()
    old = await snapshot(store, names=("first", "second"))
    calls = []
    r = manager(store, calls)
    await r.recover_completed_prefix(old, **FLAGS)
    assert not calls
    assert (await store.load("id")).status is SagaStatus.COMPLETED
    await r.close()


@pytest.mark.parametrize("flag", list(FLAGS))
@pytest.mark.parametrize("bad", [False, None, 1])
async def test_flags_must_be_exactly_true(flag, bad):
    store = InMemorySagaStore()
    old = await snapshot(store)
    calls = []
    r = manager(store, calls)
    with pytest.raises(ValueError, match="confirmed"):
        await r.recover_completed_prefix(old, **(FLAGS | {flag: bad}))
    assert await store.load("id") == old
    assert not calls
    await r.close()


@pytest.mark.parametrize(
    "defect",
    [
        "none",
        "empty",
        "pending",
        "compensating",
        "terminal",
        "overall_error",
        "overall_completed",
        "step_running",
        "step_failed",
        "step_compensated",
        "step_error",
        "step_started",
        "step_completed",
        "step_attempts",
        "bad_data",
        "bad_output",
        "wrong_kind",
        "wrong_version",
        "no_factory",
    ],
)
async def test_refuses_unsafe_snapshot_before_checkpoint(defect):
    store = InMemorySagaStore()
    old = await snapshot(store)
    base = deepcopy(old)
    if defect == "none":
        old = None
    elif defect == "empty":
        old.steps.clear()
    elif defect == "pending":
        old.status = SagaStatus.PENDING
    elif defect == "compensating":
        old.status = SagaStatus.COMPENSATING
    elif defect == "terminal":
        old.status = SagaStatus.COMPLETED
    elif defect == "overall_error":
        old.error = "bad"
    elif defect == "overall_completed":
        old.completed_at = datetime.now(UTC)
    elif defect == "step_running":
        old.steps["first"].status = SagaStepStatus.RUNNING
    elif defect == "step_failed":
        old.steps["first"].status = SagaStepStatus.FAILED
    elif defect == "step_compensated":
        old.steps["first"].status = SagaStepStatus.COMPENSATED
    elif defect == "step_error":
        old.steps["first"].error = "bad"
    elif defect == "step_started":
        old.steps["first"].started_at = None
    elif defect == "step_completed":
        old.steps["first"].completed_at = None
    elif defect == "step_attempts":
        old.steps["first"].attempts = 0
    elif defect == "bad_data":
        old.data["x"] = object()
    elif defect == "bad_output":
        old.steps["first"].output["x"] = float("nan")
    elif defect == "wrong_kind":
        old.runner_kind = "graph"
    elif defect == "wrong_version":
        old.definition_version = "other"
    calls = []
    r = manager(store, calls)
    if defect == "no_factory":
        r._factories.clear()
    with pytest.raises(EventStoreError):
        await r.recover_completed_prefix(old, **FLAGS)
    assert await store.load("id") == base
    assert not calls
    await r.close()


@pytest.mark.parametrize(
    "names", [("second",), ("first", "extra"), ("first", "second", "extra")]
)
async def test_plan_prefix_mismatch_stops_before_any_action(names):
    store = InMemorySagaStore()
    old = await snapshot(store, names=names)
    calls = []
    r = manager(store, calls)
    with pytest.raises(EventStoreError, match="not a completed plan prefix"):
        await r.recover_completed_prefix(old, **FLAGS)
    saved = await store.load("id")
    assert saved.status is SagaStatus.RUNNING
    assert saved.steps == old.steps
    assert saved.updated_at != old.updated_at  # checkpoint precedes plan setup
    assert not calls
    await r.close()


async def test_setup_failure_does_not_mark_preexisting_prefix_failed():
    store = InMemorySagaStore()
    old = await snapshot(store)

    class Bad(SagaBase):
        name = "s"

        def __init__(self):
            raise ValueError("private")

    r = SagaManagerProtocol(store)
    r.register(Bad, version="v1")
    with pytest.raises(EventStoreError, match="prepare saga recovery") as exc:
        await r.recover_completed_prefix(old, **FLAGS)
    assert "private" not in str(exc.value)
    saved = await store.load("id")
    assert saved.status is SagaStatus.RUNNING
    assert saved.steps == old.steps
    assert saved.updated_at != old.updated_at
    await r.close()


@pytest.mark.parametrize("mode", ["raise", "cancel", "invalid", "reject"])
async def test_unacknowledged_checkpoint_prevents_setup_and_actions(mode):
    entered = asyncio.Event()

    class Store(InMemorySagaStore):
        async def save_checkpoint(self, expected, updated):
            if mode == "reject":
                entered.set()
                return False
            result = await super().save_checkpoint(expected, updated)
            entered.set()
            if mode == "cancel":
                await asyncio.Event().wait()
            if mode == "raise":
                raise OSError("private")
            return 1

    store = Store()
    old = await snapshot(store)
    calls = []

    class Saga(make_saga(calls)):
        def __init__(self):
            calls.append("setup")
            super().__init__()

    r = SagaManagerProtocol(store)
    r.register(Saga, version="v1")
    task = asyncio.create_task(r.recover_completed_prefix(old, **FLAGS))
    await asyncio.wait_for(entered.wait(), 2)
    if mode == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(EventStoreError) as exc:
            await task
        assert "private" not in str(exc.value)
    assert not calls
    saved = await store.load("id")
    assert saved.steps == old.steps
    assert (saved.updated_at == old.updated_at) == (mode == "reject")
    await r.close()


async def test_same_snapshot_recovery_race_and_local_close():
    store = InMemorySagaStore()
    old = await snapshot(store)
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []
    r1 = manager(store, calls, wait=(entered, release))
    r2 = manager(store, calls)
    task = asyncio.create_task(r1.recover_completed_prefix(old, **FLAGS))
    await asyncio.wait_for(entered.wait(), 2)
    with pytest.raises(EventStoreError, match="active"):
        await r1.recover_completed_prefix(old, **FLAGS)
    with pytest.raises(EventStoreError, match="checkpoint did not match"):
        await r2.recover_completed_prefix(old, **FLAGS)
    closing = asyncio.create_task(r1.close(cancel=True))
    await asyncio.sleep(0)
    assert not task.done()
    assert not closing.done()
    release.set()
    await asyncio.wait_for(task, 2)
    await asyncio.wait_for(closing, 2)
    await r2.close()
    assert len(calls) == 1


async def test_later_failure_compensates_all_original_prefix_in_reverse_order():
    calls = []

    class Saga(SagaBase):
        name = "s"

        @saga_step("first", max_retries=0)
        async def a(self, ctx):
            calls.append("first")
            return SagaStepResult.Ok()

        @saga_step("first", compensation=True)
        async def b(self, ctx):
            calls.append("undo-first")
            return SagaStepResult.Ok()

        @saga_step("second", max_retries=0)
        async def c(self, ctx):
            calls.append("second")
            return SagaStepResult.Ok()

        @saga_step("second", compensation=True)
        async def d(self, ctx):
            calls.append("undo-second")
            return SagaStepResult.Ok()

        @saga_step("third", max_retries=0)
        async def e(self, ctx):
            calls.append(("third", set(ctx.step_results)))
            return SagaStepResult.fail("fail")

    store = InMemorySagaStore()
    old = await snapshot(store, names=("first", "second"))
    r = SagaManagerProtocol(store)
    r.register(Saga, version="v1")
    await r.recover_completed_prefix(old, **FLAGS)
    assert calls == [("third", {"first", "second"}), "undo-second", "undo-first"]
    assert (await store.load("id")).status is SagaStatus.COMPENSATED
    await r.close()


async def test_cancelled_resumed_action_leaves_running_intent_and_cannot_be_resumed():
    store = InMemorySagaStore()
    old = await snapshot(store)
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []
    r = manager(store, calls, wait=(entered, release))
    task = asyncio.create_task(r.recover_completed_prefix(old, **FLAGS))
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    current = await store.load("id")
    assert current.steps["second"].status is SagaStepStatus.RUNNING
    with pytest.raises(EventStoreError, match="Invalid completed-prefix"):
        await r.recover_completed_prefix(current, **FLAGS)
    await r.close()


async def test_legacy_unknown_labels_are_preserved_not_validated_as_provenance():
    store = InMemorySagaStore()
    old = await snapshot(store, kind=None, version=None)
    calls = []
    r = manager(store, calls)
    await r.recover_completed_prefix(old, **FLAGS)
    saved = await store.load("id")
    assert saved.runner_kind is None
    assert saved.definition_version is None
    assert len(calls) == 1
    await r.close()


async def test_snapshot_and_factory_are_pinned_before_checkpoint_wait():
    entered, release = asyncio.Event(), asyncio.Event()

    class Paused(InMemorySagaStore):
        first = True

        async def save_checkpoint(self, expected, updated):
            if self.first:
                self.first = False
                entered.set()
                await release.wait()
            return await super().save_checkpoint(expected, updated)

    store = Paused()
    old = await snapshot(store)
    calls, replacements = [], []
    r = manager(store, calls)
    task = asyncio.create_task(r.recover_completed_prefix(old, **FLAGS))
    await asyncio.wait_for(entered.wait(), 2)
    old.steps["first"].output["ticket"] = 999
    old.data["original"].append(999)
    r.register(make_saga(replacements), version="v1")
    release.set()
    await task
    assert calls == [("second", {"original": [1]}, {"first": {"ticket": 17}}, {})]
    assert replacements == []
    await r.close()


async def test_false_context_attestation_does_not_restore_ephemeral_state():
    committed = asyncio.Event()

    class Paused(InMemorySagaStore):
        pause = True

        async def save_checkpoint(self, expected, updated):
            result = await super().save_checkpoint(expected, updated)
            first = updated.steps.get("first")
            if self.pause and first and first.status is SagaStepStatus.COMPLETED:
                committed.set()
                await asyncio.Event().wait()
            return result

    seen = []

    class Saga(SagaBase):
        name = "s"

        @saga_step("first", max_retries=0)
        async def a(self, ctx):
            ctx.data["transient"] = "value"
            ctx.metadata["key"] = "value"
            return SagaStepResult.Ok({"ticket": 17})

        @saga_step("second", max_retries=0)
        async def b(self, ctx):
            seen.append(
                (
                    ctx.data.get("transient"),
                    dict(ctx.metadata),
                    ctx.step_results["first"],
                )
            )
            return SagaStepResult.Ok()

    store = Paused()
    original = SagaManagerProtocol(store)
    original.register(Saga, version="v1")
    saga_id = await original.start("s", {"original": [1]})
    task = next(iter(original._background_tasks))
    await asyncio.wait_for(committed.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await original.close()
    old = await store.load(saga_id)
    assert "transient" not in old.data
    store.pause = False
    resumed = SagaManagerProtocol(store)
    resumed.register(Saga, version="v1")
    # Deliberately false attestation: metadata and top-level changes are missing.
    await resumed.recover_completed_prefix(old, **FLAGS)
    assert seen == [(None, {}, {"ticket": 17})]
    await resumed.close()


async def test_explicit_reconstructed_context_is_used_for_action_and_compensation():
    from quadkit.events.sagas import SagaContext

    store = InMemorySagaStore()
    old = await snapshot(store)
    calls = []
    r = manager(store, calls, fail=True)
    context = SagaContext(
        "id",
        "s",
        data={"operator": [2]},
        step_results={"first": {"ticket": 123}, "extra": {"value": 7}},
        metadata={"session": "restored"},
    )
    await r.recover_completed_prefix(old, reconstructed_context=context, **FLAGS)
    assert calls == [
        (
            "second",
            {"operator": [2]},
            {"first": {"ticket": 123}, "extra": {"value": 7}},
            {"session": "restored"},
        ),
        ("undo-first", {"first": {"ticket": 123}, "extra": {"value": 7}}),
    ]
    saved = await store.load("id")
    assert saved.data == old.data
    assert saved.steps["first"].output == old.steps["first"].output
    assert saved.status is SagaStatus.COMPENSATED
    assert context.data == {"operator": [2]}
    await r.close()


@pytest.mark.parametrize(
    "defect",
    [
        "wrong_type",
        "wrong_id",
        "wrong_name",
        "id_subclass",
        "bad_data",
        "data_subclass",
        "bad_results",
        "bad_metadata",
        "cyclic",
        "nonfinite",
        "surrogate",
    ],
)
async def test_invalid_explicit_context_fails_before_store_io_or_setup(defect):
    from unittest.mock import AsyncMock

    from quadkit.events.sagas import SagaContext

    store = InMemorySagaStore()
    old = await snapshot(store)
    store.save_checkpoint = AsyncMock(wraps=store.save_checkpoint)
    calls = []
    r = manager(store, calls)
    context = SagaContext("id", "s", data={}, step_results={}, metadata={})
    if defect == "wrong_type":
        context = {}
    elif defect == "wrong_id":
        context.saga_id = "other"
    elif defect == "wrong_name":
        context.saga_name = "other"
    elif defect == "id_subclass":

        class Substr(str):
            __slots__ = ()

        context.saga_id = Substr("id")
    elif defect == "bad_data":
        context.data = []
    elif defect == "data_subclass":

        class Subdict(dict):
            pass

        context.data = Subdict()
    elif defect == "bad_results":
        context.step_results = {"x": object()}
    elif defect == "bad_metadata":
        context.metadata = {1: "bad"}
    elif defect == "cyclic":
        context.data["self"] = context.data
    elif defect == "nonfinite":
        context.data["x"] = float("nan")
    elif defect == "surrogate":
        context.metadata["x"] = "\ud800"
    with pytest.raises(EventStoreError, match="Invalid reconstructed saga context"):
        await r.recover_completed_prefix(old, reconstructed_context=context, **FLAGS)
    store.save_checkpoint.assert_not_awaited()
    assert await store.load("id") == old
    assert not calls
    await r.close()


async def test_explicit_context_is_detached_before_await_and_results_do_not_alias_record():
    from quadkit.events.sagas import SagaContext

    entered, release = asyncio.Event(), asyncio.Event()

    class Paused(InMemorySagaStore):
        pause = True

        async def save_checkpoint(self, expected, updated):
            if self.pause:
                self.pause = False
                entered.set()
                await release.wait()
            return await super().save_checkpoint(expected, updated)

    calls = []

    class Saga(SagaBase):
        name = "s"

        @saga_step("first", max_retries=0)
        async def a(self, ctx):
            raise AssertionError("must not run")

        @saga_step("second", max_retries=0)
        async def b(self, ctx):
            calls.append(deepcopy((ctx.data, ctx.step_results, ctx.metadata)))
            ctx.data["x"].append(10)
            ctx.step_results["first"]["ticket"] = 44
            ctx.metadata["x"].append(10)
            return SagaStepResult.Ok()

    store = Paused()
    old = await snapshot(store)
    ctx = SagaContext("id", "s", {"x": [1]}, {"first": {"ticket": 3}}, {"x": [4]})
    r = SagaManagerProtocol(store)
    r.register(Saga, version="v1")
    task = asyncio.create_task(
        r.recover_completed_prefix(old, reconstructed_context=ctx, **FLAGS)
    )
    await asyncio.wait_for(entered.wait(), 2)
    ctx.data["x"].append(9)
    ctx.step_results["first"]["ticket"] = 999
    ctx.metadata["x"].append(9)
    release.set()
    await task
    assert calls == [({"x": [1]}, {"first": {"ticket": 3}}, {"x": [4]})]
    saved = await store.load("id")
    assert saved.data == old.data
    assert saved.steps["first"].output == {"ticket": 17}
    await r.close()
