"""Saga shutdown and durable state with SQLite and PostgreSQL."""

# ruff: noqa: D103

import asyncio
import os
from uuid import uuid4

import pytest
import pytest_asyncio

from quadkit.events.exceptions import EventStoreError
from quadkit.events.sagas.base import SagaBase, saga_step
from quadkit.events.sagas.context import SagaStepResult
from quadkit.events.sagas.manager import SagaManagerProtocol
from quadkit.events.sagas.orchestrator import OrchestratedStep, SagaOrchestrator
from quadkit.events.sagas.sql import SqlSagaStore
from quadkit.events.sagas.types import SagaStatus

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest_asyncio.fixture(params=["sqlite", "postgres"])
async def stores(request, tmp_path):
    if request.param == "postgres":
        url = os.environ.get("QUADKIT_TEST_POSTGRES_URL")
        if not url:
            pytest.skip("QUADKIT_TEST_POSTGRES_URL is required")
        pytest.importorskip("asyncpg")
        from quadkit.sql.providers.postgres_provider import PostgresProvider

        a, b = PostgresProvider(url), PostgresProvider(url)
    else:
        pytest.importorskip("sqlalchemy")
        pytest.importorskip("aiosqlite")
        from quadkit.sql.providers.sqlite_provider import SQLiteProvider

        path = str(tmp_path / "sagas.sqlite")
        a, b = SQLiteProvider(path), SQLiteProvider(path)
    await a.connect()
    await b.connect()
    schema = None
    if request.param == "postgres":
        schema = f"saga_lifecycle_{uuid4().hex}"
        await a.execute(f'CREATE SCHEMA "{schema}"')
        await a.execute(f'SET search_path TO "{schema}"')
        await b.execute(f'SET search_path TO "{schema}"')
    try:
        store_a, store_b = SqlSagaStore(a), SqlSagaStore(b)
        await store_a.initialize()
        yield store_a, store_b
    finally:
        if schema:
            await a.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        await b.disconnect()
        await a.disconnect()


def make_runner(kind, store, action):
    if kind == "sequential":
        manager = SagaManagerProtocol(store)

        class Saga(SagaBase):
            name = "order"

            @saga_step("process", max_retries=0)
            async def process(self, ctx):
                return await action(ctx)

        manager.register(Saga)
        return manager

    class Action:
        async def execute(self, ctx):
            return await action(ctx)

        async def compensate(self, ctx):
            return SagaStepResult.Ok()

    r = SagaOrchestrator(store)
    r.define("order", [OrchestratedStep("process", Action())])
    return r


@pytest.mark.parametrize("kind", ["sequential", "graph"])
async def test_draining_close_waits_for_committed_terminal_record(stores, kind):
    a, b = stores
    entered, release = asyncio.Event(), asyncio.Event()

    async def action(ctx):
        entered.set()
        await release.wait()
        return SagaStepResult.Ok({"value": 1})

    r = make_runner(kind, a, action)
    saga_id = await r.start("order")
    await asyncio.wait_for(entered.wait(), 2)
    close = asyncio.create_task(r.close())
    await asyncio.sleep(0)
    assert not close.done()
    assert (await b.load(saga_id)).status is SagaStatus.RUNNING
    release.set()
    await asyncio.wait_for(close, 2)
    record = await b.load(saga_id)
    assert record.status is SagaStatus.COMPLETED
    assert record.steps["process"].output == {"value": 1}


@pytest.mark.parametrize("kind", ["sequential", "graph"])
async def test_cancel_close_waits_for_cleanup_and_leaves_partial_effects(stores, kind):
    a, b = stores
    entered, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    effects = []

    async def action(ctx):
        effects.append("effect")
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()

    r = make_runner(kind, a, action)
    saga_id = await r.start("order")
    await asyncio.wait_for(entered.wait(), 2)
    close = asyncio.create_task(r.close(cancel=True))
    await asyncio.wait_for(cleaning.wait(), 2)
    assert not close.done()
    release.set()
    await asyncio.wait_for(close, 2)
    assert effects == ["effect"]
    assert (await b.load(saga_id)).status is SagaStatus.RUNNING
    if kind == "sequential":
        recovered = make_runner(kind, b, action)
        with pytest.raises(EventStoreError, match="not pristine pending"):
            await recovered.recover_pending(
                saga_id, confirm_fenced=True, confirm_compatible=True
            )
        await recovered.close()


async def test_cancel_close_during_committed_admission_leaves_recoverable_pending(
    stores,
):
    a, b = stores
    entered, release = asyncio.Event(), asyncio.Event()

    class PausedStore(SqlSagaStore):
        async def create(self, record):
            result = await super().create(record)
            entered.set()
            await release.wait()
            return result

    effects = []

    async def action(ctx):
        effects.append(1)
        return SagaStepResult.Ok()

    r = make_runner("sequential", PausedStore(a._db), action)
    starting = asyncio.create_task(r.start("order"))
    await asyncio.wait_for(entered.wait(), 2)
    closing = asyncio.create_task(r.close(cancel=True))
    await asyncio.sleep(0)
    assert not closing.done()
    release.set()
    saga_id = await starting
    await asyncio.wait_for(closing, 2)
    assert effects == []
    assert (await b.load(saga_id)).status is SagaStatus.PENDING
    replacement = make_runner("sequential", b, action)
    await replacement.recover_pending(
        saga_id, confirm_fenced=True, confirm_compatible=True
    )
    await replacement.close()
    assert effects == [1]
    assert (await a.load(saga_id)).status is SagaStatus.COMPLETED


def two_step_runner(kind, store, entered, release, calls):
    async def first(ctx):
        calls.append("first-effect")
        entered.set()
        await release.wait()
        return SagaStepResult.Ok({"ok": True})

    async def second(ctx):
        calls.append("second-effect")
        return SagaStepResult.Ok()

    if kind == "sequential":

        class Saga(SagaBase):
            name = "order"

            @saga_step("first", max_retries=0)
            async def a(self, ctx):
                return await first(ctx)

            @saga_step("second", max_retries=0)
            async def b(self, ctx):
                return await second(ctx)

        r = SagaManagerProtocol(store)
        r.register(Saga)
    else:

        class Action:
            def __init__(self, fn):
                self.fn = fn

            async def execute(self, ctx):
                return await self.fn(ctx)

            async def compensate(self, ctx):
                calls.append("compensation")
                return SagaStepResult.Ok()

        r = SagaOrchestrator(store)
        r.define(
            "order",
            [
                OrchestratedStep("first", Action(first), next_step="second"),
                OrchestratedStep("second", Action(second)),
            ],
        )
    return r


@pytest.mark.parametrize("kind", ["sequential", "graph"])
async def test_abandonment_during_action_blocks_stale_checkpoint_and_next_step(
    stores, kind
):
    from quadkit.events.sagas import abandon_interrupted

    a, b = stores
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []
    r = two_step_runner(kind, a, entered, release, calls)
    saga_id = await r.start("order")
    task = next(iter(r._background_tasks))
    await asyncio.wait_for(entered.wait(), 2)
    snapshot = await b.load(saga_id)
    # Deliberately false attestation: the first effect already happened and the
    # action is still active. CAS does not make such abandonment safe.
    assert await abandon_interrupted(
        b, snapshot, confirm_fenced=True, confirm_reconciled=True
    )
    release.set()
    with pytest.raises(EventStoreError, match="checkpoint did not match"):
        await task
    await r.close()
    record = await b.load(saga_id)
    assert record.status is SagaStatus.FAILED
    assert record.steps["first"].status.value == "running"
    assert record.steps["first"].attempts == 1
    assert calls == ["first-effect"]


@pytest.mark.parametrize("kind", ["sequential", "graph"])
async def test_abandonment_before_initial_checkpoint_prevents_actions(stores, kind):
    from quadkit.events.sagas import abandon_interrupted

    a, b = stores
    checkpoint_entered, checkpoint_release = asyncio.Event(), asyncio.Event()

    class Paused(SqlSagaStore):
        async def save_checkpoint(self, expected, updated):
            checkpoint_entered.set()
            await checkpoint_release.wait()
            return await super().save_checkpoint(expected, updated)

    calls = []
    entered, release = asyncio.Event(), asyncio.Event()
    r = two_step_runner(kind, Paused(a._db), entered, release, calls)
    saga_id = await r.start("order")
    task = next(iter(r._background_tasks))
    await asyncio.wait_for(checkpoint_entered.wait(), 2)
    prior = await b.load(saga_id)
    assert await abandon_interrupted(
        b, prior, confirm_fenced=True, confirm_reconciled=True
    )
    checkpoint_release.set()
    with pytest.raises(EventStoreError, match="checkpoint did not match"):
        await task
    await r.close()
    assert calls == []
    assert (await b.load(saga_id)).status is SagaStatus.FAILED


@pytest.mark.parametrize("kind", ["sequential", "graph"])
async def test_lost_post_action_checkpoint_ack_stops_later_actions(stores, kind):
    a, b = stores

    class Lost(SqlSagaStore):
        count = 0

        async def save_checkpoint(self, expected, updated):
            self.count += 1
            result = await super().save_checkpoint(expected, updated)
            if self.count == 3:
                raise OSError("private")
            return result

    entered, release = asyncio.Event(), asyncio.Event()
    release.set()
    calls = []
    r = two_step_runner(kind, Lost(a._db), entered, release, calls)
    saga_id = await r.start("order")
    task = next(iter(r._background_tasks))
    with pytest.raises(EventStoreError, match="outcome unknown") as exc:
        await task
    assert "private" not in str(exc.value)
    await r.close()
    record = await b.load(saga_id)
    assert record.status is SagaStatus.RUNNING
    assert len(record.steps) == 1
    assert calls == ["first-effect"]


@pytest.mark.parametrize("kind", ["sequential", "graph"])
@pytest.mark.parametrize("mode", ["raise", "cancel"])
async def test_committed_intent_lost_ack_never_starts_action(stores, kind, mode):
    a, b = stores
    committed = asyncio.Event()

    class Lost(SqlSagaStore):
        count = 0

        async def save_checkpoint(self, expected, updated):
            self.count += 1
            result = await super().save_checkpoint(expected, updated)
            if self.count == 2:
                committed.set()
                if mode == "cancel":
                    await asyncio.Event().wait()
                raise OSError("private reply")
            return result

    calls = []
    entered, release = asyncio.Event(), asyncio.Event()
    r = two_step_runner(kind, Lost(a._db), entered, release, calls)
    saga_id = await r.start("order")
    task = next(iter(r._background_tasks))
    await asyncio.wait_for(committed.wait(), 2)
    if mode == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(EventStoreError, match="outcome unknown") as exc:
            await task
        assert "private" not in str(exc.value)
    await r.close()
    record = await b.load(saga_id)
    assert record.status is SagaStatus.RUNNING
    assert record.steps["first"].status.value == "running"
    assert record.steps["first"].attempts == 1
    assert calls == []


async def test_sql_changed_state_after_failed_attempt_stops_retry(stores):
    from quadkit.events.sagas import abandon_interrupted

    a, b = stores
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    class Saga(SagaBase):
        name = "order"

        @saga_step("first", max_retries=3, retry_delay=0)
        async def run(self, ctx):
            calls.append("effect")
            entered.set()
            await release.wait()
            raise OSError("failure after effect")

    r = SagaManagerProtocol(a)
    r.register(Saga)
    saga_id = await r.start("order")
    task = next(iter(r._background_tasks))
    await asyncio.wait_for(entered.wait(), 2)
    observed = await b.load(saga_id)
    assert observed.steps["first"].attempts == 1
    # False attestations demonstrate that an already-performed effect remains.
    assert await abandon_interrupted(
        b, observed, confirm_fenced=True, confirm_reconciled=True
    )
    release.set()
    with pytest.raises(EventStoreError, match="checkpoint did not match"):
        await task
    await r.close()
    assert calls == ["effect"]
    final = await a.load(saga_id)
    assert final.status is SagaStatus.FAILED
    assert final.steps["first"].attempts == 1


def parallel_graph(store, run):
    class Action:
        async def execute(self, ctx):
            return await run(ctx)

        async def compensate(self, ctx):
            return SagaStepResult.Ok()

    action = Action()
    r = SagaOrchestrator(store)
    r.define(
        "order",
        [
            OrchestratedStep(
                "group",
                action,
                parallel=[
                    OrchestratedStep("first", action),
                    OrchestratedStep(
                        "nested",
                        action,
                        parallel=[
                            OrchestratedStep("second", action),
                            OrchestratedStep("third", action),
                        ],
                    ),
                ],
            )
        ],
    )
    return r


def assert_parallel_intents(record):
    assert set(record.steps) == {"group", "first", "nested", "second", "third"}
    assert all(
        x.status.value == "running" and x.attempts == 1 for x in record.steps.values()
    )
    assert all(
        x.started_at is not None and x.completed_at is None
        for x in record.steps.values()
    )


@pytest.mark.parametrize("mode", ["raise", "cancel"])
async def test_sql_lost_parallel_intent_reply_stops_whole_subtree(stores, mode):
    a, b = stores
    committed = asyncio.Event()

    class Lost(SqlSagaStore):
        count = 0

        async def save_checkpoint(self, expected, updated):
            self.count += 1
            result = await super().save_checkpoint(expected, updated)
            if self.count == 2:
                committed.set()
                if mode == "cancel":
                    await asyncio.Event().wait()
                raise OSError("private reply")
            return result

    effects = []

    async def run(ctx):
        effects.append("effect")
        return SagaStepResult.Ok()

    r = parallel_graph(Lost(a._db), run)
    saga_id = await r.start("order")
    task = next(iter(r._background_tasks))
    await asyncio.wait_for(committed.wait(), 2)
    if mode == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(EventStoreError, match="outcome unknown") as exc:
            await task
        assert "private" not in str(exc.value)
    assert effects == []
    saved = await b.load(saga_id)
    assert saved.status is SagaStatus.RUNNING
    assert_parallel_intents(saved)
    await r.close()


async def test_sql_parallel_intents_and_abandonment_during_actions(stores):
    from quadkit.events.sagas import abandon_interrupted

    a, b = stores
    entered, release = asyncio.Event(), asyncio.Event()
    effects = []

    async def run(ctx):
        effects.append("effect")
        if len(effects) == 3:
            entered.set()
        await release.wait()
        return SagaStepResult.Ok()

    r = parallel_graph(a, run)
    saga_id = await r.start("order")
    task = next(iter(r._background_tasks))
    await asyncio.wait_for(entered.wait(), 2)
    saved = await b.load(saga_id)
    assert_parallel_intents(saved)
    # This intentionally false attestation does not fence the in-flight actions.
    assert await abandon_interrupted(
        b, saved, confirm_fenced=True, confirm_reconciled=True
    )
    release.set()
    with pytest.raises(EventStoreError, match="checkpoint did not match"):
        await task
    assert len(effects) == 3
    final = await b.load(saga_id)
    assert final.status is SagaStatus.FAILED
    assert_parallel_intents(final)
    await r.close()


async def test_sql_stale_subtree_intent_stops_before_any_child(stores):
    from quadkit.events.sagas import abandon_interrupted

    a, b = stores
    entered, release = asyncio.Event(), asyncio.Event()
    effects = []

    class Paused(SqlSagaStore):
        async def save_checkpoint(self, expected, updated):
            if "group" in updated.steps and "group" not in expected.steps:
                entered.set()
                await release.wait()
            return await super().save_checkpoint(expected, updated)

    class Action:
        def __init__(self, name):
            self.name = name

        async def execute(self, ctx):
            effects.append(self.name)
            return SagaStepResult.Ok()

        async def compensate(self, ctx):
            effects.append("undo")
            return SagaStepResult.Ok()

    r = SagaOrchestrator(Paused(a._db))
    r.define(
        "order",
        [
            OrchestratedStep("start", Action("start"), next_step="group"),
            OrchestratedStep(
                "group",
                Action("unused"),
                parallel=[
                    OrchestratedStep("one", Action("one")),
                    OrchestratedStep("two", Action("two")),
                ],
            ),
        ],
    )
    saga_id = await r.start("order")
    task = next(iter(r._background_tasks))
    await asyncio.wait_for(entered.wait(), 2)
    saved = await b.load(saga_id)
    assert set(saved.steps) == {"start"}
    assert saved.steps["start"].status.value == "completed"
    # False attestations deliberately probe the failed comparison.
    assert await abandon_interrupted(
        b, saved, confirm_fenced=True, confirm_reconciled=True
    )
    release.set()
    with pytest.raises(EventStoreError, match="checkpoint did not match"):
        await task
    final = await b.load(saga_id)
    assert final.status is SagaStatus.FAILED
    assert set(final.steps) == {"start"}
    assert effects == ["start"]
    await r.close()


@pytest.mark.parametrize("kind", ["sequential", "graph"])
async def test_sql_recover_unstarted_after_cancelled_initial_checkpoint(stores, kind):
    a, b = stores
    committed = asyncio.Event()

    class CancelAfterCommit(SqlSagaStore):
        async def save_checkpoint(self, expected, updated):
            result = await super().save_checkpoint(expected, updated)
            committed.set()
            await asyncio.Event().wait()
            return result

    effects = []

    async def action(ctx):
        effects.append("action")
        return SagaStepResult.Ok()

    original = make_runner(kind, CancelAfterCommit(a._db), action)
    saga_id = await original.start("order", {"value": [1]})
    task = next(iter(original._background_tasks))
    await asyncio.wait_for(committed.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await original.close()
    assert not effects
    snapshot = await b.load(saga_id)
    assert snapshot.status is SagaStatus.RUNNING
    assert snapshot.steps == {}
    recovered = make_runner(kind, b, action)
    await recovered.recover_unstarted(
        snapshot, confirm_fenced=True, confirm_compatible=True, confirm_reconciled=True
    )
    assert effects == ["action"]
    assert (await a.load(saga_id)).status is SagaStatus.COMPLETED
    await recovered.close()


@pytest.mark.parametrize("kind", ["sequential", "graph"])
async def test_sql_competing_unstarted_recoveries_compare_same_snapshot(stores, kind):
    from quadkit.events.sagas import SagaRecord

    a, b = stores
    record = SagaRecord("id", "order", runner_kind=kind)
    assert await a.create(record)
    assert await a.claim_pending(record)
    snapshot = await b.load("id")
    entered, release = asyncio.Event(), asyncio.Event()
    in_action, finish = asyncio.Event(), asyncio.Event()

    class Paused(SqlSagaStore):
        async def save_checkpoint(self, expected, updated):
            entered.set()
            await release.wait()
            return await super().save_checkpoint(expected, updated)

    effects = []

    async def action(ctx):
        effects.append("action")
        in_action.set()
        await finish.wait()
        return SagaStepResult.Ok()

    one = make_runner(kind, Paused(a._db), action)
    two = make_runner(kind, b, action)
    flags = {
        "confirm_fenced": True,
        "confirm_compatible": True,
        "confirm_reconciled": True,
    }
    first = asyncio.create_task(one.recover_unstarted(snapshot, **flags))
    await asyncio.wait_for(entered.wait(), 2)
    second = asyncio.create_task(two.recover_unstarted(snapshot, **flags))
    await asyncio.wait_for(in_action.wait(), 2)
    release.set()
    with pytest.raises(EventStoreError, match="checkpoint did not match"):
        await first
    finish.set()
    await asyncio.wait_for(second, 2)
    assert effects == ["action"]
    assert (await a.load("id")).status is SagaStatus.COMPLETED
    await one.close()
    await two.close()


@pytest.mark.parametrize("kind", ["sequential", "graph"])
@pytest.mark.parametrize("mode", ["raise", "cancel"])
async def test_sql_lost_unstarted_recovery_checkpoint_stops_before_action(
    stores, kind, mode
):
    from quadkit.events.sagas import SagaRecord

    a, b = stores
    record = SagaRecord("id", "order", runner_kind=kind)
    assert await a.create(record)
    assert await a.claim_pending(record)
    snapshot = await b.load("id")
    committed = asyncio.Event()

    class Lost(SqlSagaStore):
        async def save_checkpoint(self, expected, updated):
            result = await super().save_checkpoint(expected, updated)
            committed.set()
            if mode == "cancel":
                await asyncio.Event().wait()
            raise OSError("private")

    effects = []

    async def action(ctx):
        effects.append("action")
        return SagaStepResult.Ok()

    r = make_runner(kind, Lost(a._db), action)
    task = asyncio.create_task(
        r.recover_unstarted(
            snapshot,
            confirm_fenced=True,
            confirm_compatible=True,
            confirm_reconciled=True,
        )
    )
    await asyncio.wait_for(committed.wait(), 2)
    if mode == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(EventStoreError, match="outcome unknown") as exc:
            await task
        assert "private" not in str(exc.value)
    saved = await b.load("id")
    assert saved.status is SagaStatus.RUNNING
    assert saved.steps == {}
    assert saved.updated_at != snapshot.updated_at
    assert effects == []
    await r.close()


def prefix_saga(effects, *, fail=False, wait=None):
    class Saga(SagaBase):
        name = "order"

        @saga_step("first", max_retries=0)
        async def a(self, ctx):
            effects.append("first")
            return SagaStepResult.Ok({"ticket": 17})

        @saga_step("first", compensation=True)
        async def b(self, ctx):
            effects.append(("undo", ctx.step_results["first"]["ticket"]))
            return SagaStepResult.Ok()

        @saga_step("second", max_retries=0)
        async def c(self, ctx):
            effects.append(
                (
                    "second",
                    ctx.data["value"],
                    ctx.step_results["first"]["ticket"],
                    dict(ctx.metadata),
                )
            )
            if wait:
                wait[0].set()
                await wait[1].wait()
            return SagaStepResult.fail("failure") if fail else SagaStepResult.Ok()

    return Saga


async def committed_prefix(store, effects):
    committed = asyncio.Event()

    class Paused(SqlSagaStore):
        async def save_checkpoint(self, expected, updated):
            result = await super().save_checkpoint(expected, updated)
            state = updated.steps.get("first")
            if (
                state
                and state.status.value == "completed"
                and "second" not in updated.steps
            ):
                committed.set()
                await asyncio.Event().wait()
            return result

    original = SagaManagerProtocol(Paused(store._db))
    original.register(prefix_saga(effects), version="v1")
    saga_id = await original.start("order", {"value": 3})
    task = next(iter(original._background_tasks))
    await asyncio.wait_for(committed.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await original.close()
    return saga_id


PREFIX_FLAGS = {
    "confirm_fenced": True,
    "confirm_compatible": True,
    "confirm_reconciled": True,
    "confirm_context": True,
}


@pytest.mark.parametrize("fail", [False, True])
async def test_sql_completed_prefix_recovery_after_cancelled_checkpoint(stores, fail):
    a, b = stores
    effects = []
    saga_id = await committed_prefix(a, effects)
    snapshot = await b.load(saga_id)
    assert snapshot.status is SagaStatus.RUNNING
    assert set(snapshot.steps) == {"first"}
    assert snapshot.steps["first"].status.value == "completed"
    r = SagaManagerProtocol(b)
    r.register(prefix_saga(effects, fail=fail), version="v1")
    await r.recover_completed_prefix(snapshot, **PREFIX_FLAGS)
    final = await a.load(saga_id)
    if fail:
        assert final.status is SagaStatus.COMPENSATED
        assert effects == ["first", ("second", 3, 17, {}), ("undo", 17)]
    else:
        assert final.status is SagaStatus.COMPLETED
        assert effects == ["first", ("second", 3, 17, {})]
    await r.close()


async def test_sql_competing_completed_prefix_recoveries(stores):
    a, b = stores
    effects = []
    saga_id = await committed_prefix(a, effects)
    snapshot = await b.load(saga_id)
    entering, release = asyncio.Event(), asyncio.Event()
    action_entered, action_release = asyncio.Event(), asyncio.Event()

    class Paused(SqlSagaStore):
        async def save_checkpoint(self, expected, updated):
            entering.set()
            await release.wait()
            return await super().save_checkpoint(expected, updated)

    r1 = SagaManagerProtocol(Paused(a._db))
    r2 = SagaManagerProtocol(b)
    r1.register(prefix_saga(effects), version="v1")
    r2.register(
        prefix_saga(effects, wait=(action_entered, action_release)), version="v1"
    )
    first = asyncio.create_task(r1.recover_completed_prefix(snapshot, **PREFIX_FLAGS))
    await asyncio.wait_for(entering.wait(), 2)
    second = asyncio.create_task(r2.recover_completed_prefix(snapshot, **PREFIX_FLAGS))
    await asyncio.wait_for(action_entered.wait(), 2)
    release.set()
    with pytest.raises(EventStoreError, match="checkpoint did not match"):
        await first
    action_release.set()
    await asyncio.wait_for(second, 2)
    assert effects == ["first", ("second", 3, 17, {})]
    assert (await a.load(saga_id)).status is SagaStatus.COMPLETED
    await r1.close()
    await r2.close()


@pytest.mark.parametrize("mode", ["raise", "cancel"])
async def test_sql_lost_prefix_recovery_checkpoint_never_starts_setup(stores, mode):
    a, b = stores
    effects = []
    saga_id = await committed_prefix(a, effects)
    snapshot = await b.load(saga_id)
    committed = asyncio.Event()

    class Lost(SqlSagaStore):
        async def save_checkpoint(self, expected, updated):
            result = await super().save_checkpoint(expected, updated)
            committed.set()
            if mode == "cancel":
                await asyncio.Event().wait()
            raise OSError("private")

    class Saga(prefix_saga(effects)):
        def __init__(self):
            effects.append("setup")
            super().__init__()

    r = SagaManagerProtocol(Lost(a._db))
    r.register(Saga, version="v1")
    task = asyncio.create_task(r.recover_completed_prefix(snapshot, **PREFIX_FLAGS))
    await asyncio.wait_for(committed.wait(), 2)
    if mode == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(EventStoreError, match="outcome unknown") as exc:
            await task
        assert "private" not in str(exc.value)
    saved = await b.load(saga_id)
    assert saved.steps == snapshot.steps
    assert saved.status is SagaStatus.RUNNING
    assert saved.updated_at != snapshot.updated_at
    assert effects == ["first"]
    await r.close()


@pytest.mark.parametrize("fail", [False, True])
async def test_sql_prefix_recovery_with_operator_reconstructed_context(stores, fail):
    from quadkit.events.sagas import SagaContext

    a, b = stores
    committed = asyncio.Event()

    class Paused(SqlSagaStore):
        async def save_checkpoint(self, expected, updated):
            result = await super().save_checkpoint(expected, updated)
            step = updated.steps.get("first")
            if (
                step
                and step.status.value == "completed"
                and "second" not in updated.steps
            ):
                committed.set()
                await asyncio.Event().wait()
            return result

    effects = []

    class Saga(SagaBase):
        name = "order"

        @saga_step("first", max_retries=0)
        async def a(self, ctx):
            effects.append("first")
            ctx.data["transient"] = "provided"
            ctx.metadata["extra"] = "provided"
            return SagaStepResult.Ok({"ticket": 17})

        @saga_step("first", compensation=True)
        async def b(self, ctx):
            effects.append(
                (
                    "undo",
                    ctx.data["transient"],
                    ctx.metadata["extra"],
                    ctx.step_results["first"]["ticket"],
                )
            )
            return SagaStepResult.Ok()

        @saga_step("second", max_retries=0)
        async def c(self, ctx):
            effects.append(
                (
                    "second",
                    ctx.data["transient"],
                    ctx.metadata["extra"],
                    ctx.step_results["first"]["ticket"],
                )
            )
            return SagaStepResult.fail("failure") if fail else SagaStepResult.Ok()

    original = SagaManagerProtocol(Paused(a._db))
    original.register(Saga, version="v1")
    saga_id = await original.start("order", {"value": 3})
    task = next(iter(original._background_tasks))
    await asyncio.wait_for(committed.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await original.close()
    observed = await b.load(saga_id)
    assert observed.data == {"value": 3}
    context = SagaContext(
        saga_id,
        "order",
        data={"value": 3, "transient": "provided"},
        step_results={"first": {"ticket": 17}},
        metadata={"extra": "provided"},
    )
    recovered = SagaManagerProtocol(b)
    recovered.register(Saga, version="v1")
    await recovered.recover_completed_prefix(
        observed, reconstructed_context=context, **PREFIX_FLAGS
    )
    expected = ["first", ("second", "provided", "provided", 17)]
    if fail:
        expected.append(("undo", "provided", "provided", 17))
    assert effects == expected
    final = await a.load(saga_id)
    assert final.status is (SagaStatus.COMPENSATED if fail else SagaStatus.COMPLETED)
    assert final.data == {"value": 3}
    assert final.steps["first"].output == {"ticket": 17}
    await recovered.close()


async def test_sql_lost_recovery_checkpoint_does_not_persist_explicit_context(stores):
    from quadkit.events.sagas import SagaContext

    a, b = stores
    effects = []
    saga_id = await committed_prefix(a, effects)
    observed = await b.load(saga_id)

    class Lost(SqlSagaStore):
        async def save_checkpoint(self, expected, updated):
            await super().save_checkpoint(expected, updated)
            raise OSError("private")

    r = SagaManagerProtocol(Lost(a._db))
    r.register(prefix_saga(effects), version="v1")
    context = SagaContext(
        saga_id, "order", data={"override": True}, metadata={"private": "value"}
    )
    with pytest.raises(EventStoreError, match="outcome unknown"):
        await r.recover_completed_prefix(
            observed, reconstructed_context=context, **PREFIX_FLAGS
        )
    saved = await b.load(saga_id)
    assert saved.data == observed.data
    assert saved.steps == observed.steps
    assert saved.updated_at != observed.updated_at
    assert effects == ["first"]
    await r.close()


async def interrupted_sequential_action(store, effects):
    entered = asyncio.Event()

    class Saga(SagaBase):
        name = "order"

        @saga_step("first", max_retries=0)
        async def a(self, ctx):
            effects.append("first effect")
            entered.set()
            await asyncio.Event().wait()
            return SagaStepResult.Ok({"ticket": 17})

        @saga_step("first", compensation=True)
        async def b(self, ctx):
            effects.append(("undo first", ctx.step_results["first"]["ticket"]))
            return SagaStepResult.Ok()

        @saga_step("second", max_retries=0)
        async def c(self, ctx):
            effects.append(("second", ctx.step_results["first"]["ticket"]))
            return SagaStepResult.fail("failure")

    r = SagaManagerProtocol(store)
    r.register(Saga, version="v1")
    saga_id = await r.start("order")
    await asyncio.wait_for(entered.wait(), 2)
    await r.close(cancel=True)
    return saga_id, Saga


RECONCILE_FLAGS = {
    "confirm_fenced": True,
    "confirm_compatible": True,
    "confirm_reconciled": True,
    "confirm_effect_complete": True,
}


async def test_sql_reconcile_interrupted_action_then_recover_and_compensate(stores):
    from quadkit.events.sagas import reconcile_sequential_step_completed

    a, b = stores
    effects = []
    saga_id, saga = await interrupted_sequential_action(a, effects)
    observed = await b.load(saga_id)
    assert observed.steps["first"].status.value == "running"
    assert await reconcile_sequential_step_completed(
        b,
        observed,
        "first",
        {"ticket": 17},
        reconciliation_id="case-17",
        **RECONCILE_FLAGS,
    )
    marked = await a.load(saga_id)
    assert marked.steps["first"].status.value == "completed"
    assert marked.steps["first"].reconciliation_id == "case-17"
    assert not await reconcile_sequential_step_completed(
        a,
        observed,
        "first",
        {"ticket": 17},
        reconciliation_id="case-17",
        **RECONCILE_FLAGS,
    )
    r = SagaManagerProtocol(a)
    r.register(saga, version="v1")
    await r.recover_completed_prefix(marked, **PREFIX_FLAGS)
    final = await b.load(saga_id)
    assert final.status is SagaStatus.COMPENSATED
    assert final.steps["first"].reconciliation_id == "case-17"
    assert effects == ["first effect", ("second", 17), ("undo first", 17)]
    await r.close()


async def test_sql_competing_reconciliations_only_one_succeeds(stores):
    from quadkit.events.sagas import reconcile_sequential_step_completed

    a, b = stores
    effects = []
    saga_id, _ = await interrupted_sequential_action(a, effects)
    observed = await b.load(saga_id)

    async def decide(store, label):
        return await reconcile_sequential_step_completed(
            store,
            observed,
            "first",
            {"ticket": 17},
            reconciliation_id=label,
            **RECONCILE_FLAGS,
        )

    first, second = await asyncio.gather(decide(a, "case-a"), decide(b, "case-b"))
    assert sorted([first, second]) == [False, True]
    marked = await a.load(saga_id)
    assert marked.steps["first"].reconciliation_id in {"case-a", "case-b"}
    assert effects == ["first effect"]


@pytest.mark.parametrize("mode", ["raise", "cancel"])
async def test_sql_reconciliation_lost_ack_may_follow_commit(stores, mode):
    from quadkit.events.sagas import reconcile_sequential_step_completed

    a, b = stores
    effects = []
    saga_id, _ = await interrupted_sequential_action(a, effects)
    observed = await b.load(saga_id)
    committed = asyncio.Event()

    class Lost(SqlSagaStore):
        async def save_checkpoint(self, expected, updated):
            result = await super().save_checkpoint(expected, updated)
            committed.set()
            if mode == "cancel":
                await asyncio.Event().wait()
            raise OSError("private")

    task = asyncio.create_task(
        reconcile_sequential_step_completed(
            Lost(a._db),
            observed,
            "first",
            {"ticket": 17},
            reconciliation_id="case-17",
            **RECONCILE_FLAGS,
        )
    )
    await asyncio.wait_for(committed.wait(), 2)
    if mode == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(EventStoreError, match="outcome unknown") as exc:
            await task
        assert "private" not in str(exc.value)
    saved = await b.load(saga_id)
    assert saved.status is SagaStatus.RUNNING
    assert saved.steps["first"].status.value == "completed"
    assert saved.steps["first"].reconciliation_id == "case-17"
    assert effects == ["first effect"]


async def test_sql_checkpoint_comparison_includes_prior_reconciliation_label(stores):
    from datetime import UTC, datetime

    from quadkit.events.sagas import (
        SagaRecord,
        SagaStepRecord,
        SagaStepStatus,
        reconcile_sequential_step_completed,
    )
    from quadkit.events.sagas.sql import _step_to_dict
    from quadkit.serialization.strict_json import strict_json_dumps

    a, b = stores
    now = datetime.now(UTC)
    initial = SagaRecord(
        "id",
        "order",
        status=SagaStatus.RUNNING,
        runner_kind="sequential",
        steps={
            "first": SagaStepRecord(
                "first",
                SagaStepStatus.COMPLETED,
                now,
                now,
                {"ticket": 1},
                None,
                1,
                "case-a",
            ),
            "second": SagaStepRecord("second", SagaStepStatus.RUNNING, now, attempts=1),
        },
    )
    assert await a.create(initial)
    observed = await a.load("id")
    changed = await b.load("id")
    changed.steps["first"].reconciliation_id = "case-b"
    raw = strict_json_dumps(
        {name: _step_to_dict(step) for name, step in changed.steps.items()}
    )
    await b._db.execute(
        b._sql("UPDATE saga_records SET steps = ? WHERE saga_id = ?"), [raw, "id"]
    )
    assert not await reconcile_sequential_step_completed(
        a, observed, "second", {}, reconciliation_id="case-c", **RECONCILE_FLAGS
    )
    saved = await b.load("id")
    assert saved.steps["first"].reconciliation_id == "case-b"
    assert saved.steps["second"].status is SagaStepStatus.RUNNING


async def test_sql_explicit_null_reconciliation_field_fails_snapshot_comparison(stores):
    from quadkit.events.sagas import reconcile_sequential_step_completed
    from quadkit.events.sagas.sql import _step_to_dict
    from quadkit.serialization.strict_json import strict_json_dumps

    a, b = stores
    effects = []
    saga_id, _ = await interrupted_sequential_action(a, effects)
    old = await b.load(saga_id)
    raw_steps = {name: _step_to_dict(step) for name, step in old.steps.items()}
    raw_steps["first"]["reconciliation_id"] = None
    await b._db.execute(
        b._sql("UPDATE saga_records SET steps = ? WHERE saga_id = ?"),
        [strict_json_dumps(raw_steps), saga_id],
    )
    observed = await a.load(saga_id)
    assert observed.steps["first"].reconciliation_id is None
    assert not await reconcile_sequential_step_completed(
        a,
        observed,
        "first",
        {"ticket": 17},
        reconciliation_id="case-17",
        **RECONCILE_FLAGS,
    )
    assert (await b.load(saga_id)).steps["first"].status.value == "running"


def compensation_saga(effects, *, second_fails=False, wait=None):
    class Saga(SagaBase):
        name = "order"

        @saga_step("first", max_retries=0)
        async def a(self, ctx):
            effects.append("first")
            ctx.metadata["token"] = "restored"
            return SagaStepResult.Ok({"first": 1})

        @saga_step("first", compensation=True)
        async def b(self, ctx):
            effects.append(
                (
                    "undo first",
                    ctx.step_results["second"]["second"],
                    ctx.metadata.get("token"),
                )
            )
            if wait:
                wait[0].set()
                await wait[1].wait()
            return SagaStepResult.Ok()

        @saga_step("second", max_retries=0)
        async def c(self, ctx):
            effects.append("second")
            return SagaStepResult.Ok({"second": 2})

        @saga_step("second", compensation=True)
        async def d(self, ctx):
            effects.append("undo second")
            return SagaStepResult.fail("fail") if second_fails else SagaStepResult.Ok()

        @saga_step("third", max_retries=0)
        async def e(self, ctx):
            effects.append("third")
            return SagaStepResult.fail("action failure")

    return Saga


async def interrupted_compensation_boundary(store, effects, *, second_fails=False):
    committed = asyncio.Event()

    class Paused(SqlSagaStore):
        async def save_checkpoint(self, expected, updated):
            result = await super().save_checkpoint(expected, updated)
            step = updated.steps.get("second")
            if (
                updated.status is SagaStatus.COMPENSATING
                and step
                and step.status.value in ("compensated", "failed")
            ):
                committed.set()
                await asyncio.Event().wait()
            return result

    r = SagaManagerProtocol(Paused(store._db))
    r.register(compensation_saga(effects, second_fails=second_fails), version="v1")
    saga_id = await r.start("order", {"value": 3})
    task = next(iter(r._background_tasks))
    await asyncio.wait_for(committed.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await r.close()
    return saga_id


@pytest.mark.parametrize("second_fails", [False, True])
async def test_sql_recover_compensation_after_committed_boundary(stores, second_fails):
    from quadkit.events.sagas import SagaContext

    a, b = stores
    effects = []
    saga_id = await interrupted_compensation_boundary(
        a, effects, second_fails=second_fails
    )
    observed = await b.load(saga_id)
    assert observed.status is SagaStatus.COMPENSATING
    assert observed.steps["first"].status.value == "completed"
    assert observed.steps["second"].status.value == (
        "failed" if second_fails else "compensated"
    )
    context = SagaContext(
        saga_id,
        "order",
        {"value": 3},
        {"first": {"first": 1}, "second": {"second": 2}},
        {"token": "restored"},
    )
    r = SagaManagerProtocol(b)
    r.register(compensation_saga(effects), version="v1")
    await r.recover_compensation_boundary(
        observed, reconstructed_context=context, **PREFIX_FLAGS
    )
    saved = await a.load(saga_id)
    assert saved.status is (
        SagaStatus.FAILED if second_fails else SagaStatus.COMPENSATED
    )
    assert effects == [
        "first",
        "second",
        "third",
        "undo second",
        ("undo first", 2, "restored"),
    ]
    assert saved.steps["first"].status.value == "compensated"
    assert saved.steps["second"].status.value == (
        "failed" if second_fails else "compensated"
    )
    await r.close()


async def test_sql_competing_compensation_recoveries(stores):
    a, b = stores
    effects = []
    saga_id = await interrupted_compensation_boundary(a, effects)
    observed = await b.load(saga_id)
    paused, release = asyncio.Event(), asyncio.Event()
    in_action, finish = asyncio.Event(), asyncio.Event()

    class Paused(SqlSagaStore):
        async def save_checkpoint(self, expected, updated):
            paused.set()
            await release.wait()
            return await super().save_checkpoint(expected, updated)

    r1, r2 = SagaManagerProtocol(Paused(a._db)), SagaManagerProtocol(b)
    r1.register(compensation_saga(effects), version="v1")
    r2.register(compensation_saga(effects, wait=(in_action, finish)), version="v1")
    first = asyncio.create_task(
        r1.recover_compensation_boundary(observed, **PREFIX_FLAGS)
    )
    await asyncio.wait_for(paused.wait(), 2)
    second = asyncio.create_task(
        r2.recover_compensation_boundary(observed, **PREFIX_FLAGS)
    )
    await asyncio.wait_for(in_action.wait(), 2)
    release.set()
    with pytest.raises(EventStoreError, match="checkpoint did not match"):
        await first
    finish.set()
    await asyncio.wait_for(second, 2)
    assert effects == [
        "first",
        "second",
        "third",
        "undo second",
        ("undo first", 2, None),
    ]
    assert (await a.load(saga_id)).status is SagaStatus.COMPENSATED
    await r1.close()
    await r2.close()


@pytest.mark.parametrize("mode", ["raise", "cancel"])
async def test_sql_lost_compensation_recovery_checkpoint_stops_before_setup(
    stores, mode
):
    a, b = stores
    effects = []
    saga_id = await interrupted_compensation_boundary(a, effects)
    observed = await b.load(saga_id)
    committed = asyncio.Event()

    class Lost(SqlSagaStore):
        async def save_checkpoint(self, expected, updated):
            result = await super().save_checkpoint(expected, updated)
            committed.set()
            if mode == "cancel":
                await asyncio.Event().wait()
            raise OSError("private")

    class Saga(compensation_saga(effects)):
        def __init__(self):
            effects.append("setup")
            super().__init__()

    r = SagaManagerProtocol(Lost(a._db))
    r.register(Saga, version="v1")
    task = asyncio.create_task(
        r.recover_compensation_boundary(observed, **PREFIX_FLAGS)
    )
    await asyncio.wait_for(committed.wait(), 2)
    if mode == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(EventStoreError, match="outcome unknown") as exc:
            await task
        assert "private" not in str(exc.value)
    saved = await b.load(saga_id)
    assert saved.steps == observed.steps
    assert saved.updated_at != observed.updated_at
    assert effects == ["first", "second", "third", "undo second"]
    await r.close()


async def interrupted_sequential_compensation(store, effects):
    entered = asyncio.Event()

    class Saga(SagaBase):
        name = "order"

        @saga_step("first", max_retries=0)
        async def a(self, ctx):
            effects.append("first")
            return SagaStepResult.Ok({"first": 1})

        @saga_step("first", compensation=True)
        async def b(self, ctx):
            effects.append(("undo first", ctx.step_results["second"]["second"]))
            return SagaStepResult.Ok()

        @saga_step("second", max_retries=0)
        async def c(self, ctx):
            effects.append("second")
            return SagaStepResult.Ok({"second": 2})

        @saga_step("second", compensation=True)
        async def d(self, ctx):
            effects.append("undo second effect")
            entered.set()
            await asyncio.Event().wait()
            return SagaStepResult.Ok()

        @saga_step("third", max_retries=0)
        async def e(self, ctx):
            effects.append("third")
            return SagaStepResult.fail("failure")

    r = SagaManagerProtocol(store)
    r.register(Saga, version="v1")
    saga_id = await r.start("order")
    await asyncio.wait_for(entered.wait(), 2)
    await r.close(cancel=True)
    return saga_id, Saga


COMP_RECONCILE_FLAGS = {
    "confirm_fenced": True,
    "confirm_compatible": True,
    "confirm_reconciled": True,
    "confirm_outcome_verified": True,
}


@pytest.mark.parametrize("succeeded", [True, False])
async def test_sql_reconcile_interrupted_compensation_then_recover(stores, succeeded):
    from quadkit.events.sagas import reconcile_sequential_compensation

    a, b = stores
    effects = []
    saga_id, saga = await interrupted_sequential_compensation(a, effects)
    observed = await b.load(saga_id)
    assert observed.steps["second"].status.value == "compensating"
    assert await reconcile_sequential_compensation(
        b,
        observed,
        "second",
        succeeded=succeeded,
        reconciliation_id="comp-case",
        **COMP_RECONCILE_FLAGS,
    )
    marked = await a.load(saga_id)
    assert marked.steps["second"].status.value == (
        "compensated" if succeeded else "failed"
    )
    assert marked.steps["second"].compensation_reconciliation_id == "comp-case"
    assert marked.steps["second"].completed_at == observed.steps["second"].completed_at
    assert not await reconcile_sequential_compensation(
        a,
        observed,
        "second",
        succeeded=succeeded,
        reconciliation_id="comp-case",
        **COMP_RECONCILE_FLAGS,
    )
    r = SagaManagerProtocol(a)
    r.register(saga, version="v1")
    await r.recover_compensation_boundary(marked, **PREFIX_FLAGS)
    final = await b.load(saga_id)
    assert final.status is (SagaStatus.COMPENSATED if succeeded else SagaStatus.FAILED)
    assert final.steps["second"].compensation_reconciliation_id == "comp-case"
    assert effects == [
        "first",
        "second",
        "third",
        "undo second effect",
        ("undo first", 2),
    ]
    await r.close()


async def test_sql_competing_compensation_reconciliations(stores):
    from quadkit.events.sagas import reconcile_sequential_compensation

    a, b = stores
    effects = []
    saga_id, _ = await interrupted_sequential_compensation(a, effects)
    observed = await b.load(saga_id)

    async def decide(store, succeeded):
        return await reconcile_sequential_compensation(
            store,
            observed,
            "second",
            succeeded=succeeded,
            reconciliation_id="case-17",
            **COMP_RECONCILE_FLAGS,
        )

    first, second = await asyncio.gather(decide(a, True), decide(b, False))
    assert sorted([first, second]) == [False, True]
    final = await a.load(saga_id)
    assert final.steps["second"].compensation_reconciliation_id == "case-17"
    assert effects == ["first", "second", "third", "undo second effect"]


@pytest.mark.parametrize("mode", ["raise", "cancel"])
async def test_sql_compensation_reconciliation_lost_reply_may_follow_commit(
    stores, mode
):
    from quadkit.events.sagas import reconcile_sequential_compensation

    a, b = stores
    effects = []
    saga_id, _ = await interrupted_sequential_compensation(a, effects)
    observed = await b.load(saga_id)
    committed = asyncio.Event()

    class Lost(SqlSagaStore):
        async def save_checkpoint(self, expected, updated):
            result = await super().save_checkpoint(expected, updated)
            committed.set()
            if mode == "cancel":
                await asyncio.Event().wait()
            raise OSError("private")

    task = asyncio.create_task(
        reconcile_sequential_compensation(
            Lost(a._db),
            observed,
            "second",
            succeeded=True,
            reconciliation_id="case-17",
            **COMP_RECONCILE_FLAGS,
        )
    )
    await asyncio.wait_for(committed.wait(), 2)
    if mode == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(EventStoreError, match="outcome unknown") as exc:
            await task
        assert "private" not in str(exc.value)
    saved = await b.load(saga_id)
    assert saved.steps["second"].status.value == "compensated"
    assert saved.steps["second"].compensation_reconciliation_id == "case-17"
    assert effects == ["first", "second", "third", "undo second effect"]


async def test_sql_compensation_marker_is_in_snapshot_comparison(stores):
    from quadkit.events.sagas import reconcile_sequential_compensation
    from quadkit.events.sagas.sql import _step_to_dict
    from quadkit.serialization.strict_json import strict_json_dumps

    a, b = stores
    effects = []
    saga_id, _ = await interrupted_sequential_compensation(a, effects)
    observed = await a.load(saga_id)
    changed = await b.load(saga_id)
    changed.steps["first"].compensation_reconciliation_id = "forged"
    raw = strict_json_dumps(
        {name: _step_to_dict(step) for name, step in changed.steps.items()}
    )
    await b._db.execute(
        b._sql("UPDATE saga_records SET steps = ? WHERE saga_id = ?"), [raw, saga_id]
    )
    assert not await reconcile_sequential_compensation(
        a,
        observed,
        "second",
        succeeded=True,
        reconciliation_id="case-17",
        **COMP_RECONCILE_FLAGS,
    )
    assert (await b.load(saga_id)).steps[
        "first"
    ].compensation_reconciliation_id == "forged"


async def test_sql_both_reconciliation_labels_and_explicit_null_compatibility(stores):
    from datetime import UTC, datetime

    from quadkit.events.sagas import (
        SagaRecord,
        SagaStepRecord,
        SagaStepStatus,
        reconcile_sequential_compensation,
    )
    from quadkit.events.sagas.sql import _step_to_dict
    from quadkit.serialization.strict_json import strict_json_dumps

    a, b = stores
    now = datetime.now(UTC)
    initial = SagaRecord(
        "id",
        "order",
        status=SagaStatus.COMPENSATING,
        runner_kind="sequential",
        error="failed",
        steps={
            "first": SagaStepRecord(
                "first",
                SagaStepStatus.COMPENSATING,
                now,
                now,
                {"value": 1},
                None,
                1,
                "action-case",
            ),
            "second": SagaStepRecord(
                "second", SagaStepStatus.FAILED, now, now, {}, "failed", 1
            ),
        },
    )
    assert await a.create(initial)
    prior = await b.load("id")
    assert await reconcile_sequential_compensation(
        b,
        prior,
        "first",
        succeeded=True,
        reconciliation_id="comp-case",
        **COMP_RECONCILE_FLAGS,
    )
    marked = await a.load("id")
    assert marked.steps["first"].reconciliation_id == "action-case"
    assert marked.steps["first"].compensation_reconciliation_id == "comp-case"
    # A separately stored explicit null is accepted on read but cannot match the
    # canonical omission, so the conditional update safely refuses it.
    initial.saga_id = "other"
    assert await a.create(initial)
    snapshot = await b.load("other")
    raw = {name: _step_to_dict(step) for name, step in snapshot.steps.items()}
    raw["first"]["compensation_reconciliation_id"] = None
    await b._db.execute(
        b._sql("UPDATE saga_records SET steps = ? WHERE saga_id = ?"),
        [strict_json_dumps(raw), "other"],
    )
    reread = await a.load("other")
    assert reread.steps["first"].compensation_reconciliation_id is None
    assert not await reconcile_sequential_compensation(
        a,
        reread,
        "first",
        succeeded=True,
        reconciliation_id="comp-case",
        **COMP_RECONCILE_FLAGS,
    )
    assert (await b.load("other")).steps["first"].status is SagaStepStatus.COMPENSATING


def graph_leaf_runner(store, effects, *, terminal=False, wait=None):
    class Action:
        def __init__(self, name, fail=False):
            self.name = name
            self.fail = fail

        async def execute(self, ctx):
            effects.append((self.name, dict(ctx.data), dict(ctx.step_results)))
            if self.name == "after" and wait:
                wait[0].set()
                await wait[1].wait()
            if self.fail:
                return SagaStepResult.fail("expected failure")
            return SagaStepResult.Ok({"output": self.name})

        async def compensate(self, ctx):
            effects.append(("undo", self.name))
            return SagaStepResult.Ok()

    runner = SagaOrchestrator(store)
    runner.define(
        "graph-leaf",
        [
            OrchestratedStep("z-first", Action("first"), next_step="a-failed"),
            OrchestratedStep(
                "a-failed",
                Action("failed", fail=True),
                on_failure=None if terminal else "after",
            ),
            OrchestratedStep("after", Action("after", fail=True)),
        ],
        version="graph-v1",
    )
    return runner


async def interrupted_graph_leaf(store, effects, *, terminal=False):
    committed = asyncio.Event()

    class Paused(SqlSagaStore):
        async def save_checkpoint(self, expected, updated):
            result = await super().save_checkpoint(expected, updated)
            step = updated.steps.get("a-failed")
            if (
                step
                and step.status.value == "failed"
                and updated.status is SagaStatus.RUNNING
            ):
                committed.set()
                await asyncio.Event().wait()
            return result

    original = graph_leaf_runner(Paused(store._db), effects, terminal=terminal)
    saga_id = await original.start("graph-leaf", {"x": 9})
    task = next(iter(original._background_tasks))
    await asyncio.wait_for(committed.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await original.close()
    return saga_id


@pytest.mark.parametrize("terminal", [False, True])
async def test_sql_graph_recovery_from_committed_failed_leaf(stores, terminal):
    a, b = stores
    effects = []
    saga_id = await interrupted_graph_leaf(a, effects, terminal=terminal)
    snapshot = await b.load(saga_id)
    assert list(snapshot.steps) == ["z-first", "a-failed"]
    r = graph_leaf_runner(b, effects, terminal=terminal)
    await r.recover_leaf_boundary(snapshot, **PREFIX_FLAGS)
    final = await a.load(saga_id)
    assert final.status is SagaStatus.COMPENSATED
    assert final.error == "expected failure"
    assert effects[:2] == [
        ("first", {"x": 9}, {}),
        ("failed", {"x": 9}, {"z-first": {"output": "first"}}),
    ]
    if not terminal:
        assert effects[2] == ("after", {"x": 9}, {"z-first": {"output": "first"}})
    assert effects[-1] == ("undo", "first")
    with pytest.raises(EventStoreError, match="checkpoint did not match"):
        await r.recover_leaf_boundary(snapshot, **PREFIX_FLAGS)
    await r.close()


async def test_sql_competing_graph_leaf_recoveries(stores):
    a, b = stores
    effects = []
    saga_id = await interrupted_graph_leaf(a, effects)
    snapshot = await b.load(saga_id)
    entering, release, action_entered, action_release = (
        asyncio.Event() for _ in range(4)
    )

    class Paused(SqlSagaStore):
        async def save_checkpoint(self, expected, updated):
            entering.set()
            await release.wait()
            return await super().save_checkpoint(expected, updated)

    one = graph_leaf_runner(Paused(a._db), effects)
    two = graph_leaf_runner(b, effects, wait=(action_entered, action_release))
    first = asyncio.create_task(one.recover_leaf_boundary(snapshot, **PREFIX_FLAGS))
    await asyncio.wait_for(entering.wait(), 2)
    second = asyncio.create_task(two.recover_leaf_boundary(snapshot, **PREFIX_FLAGS))
    await asyncio.wait_for(action_entered.wait(), 2)
    release.set()
    with pytest.raises(EventStoreError, match="checkpoint did not match"):
        await first
    action_release.set()
    await asyncio.wait_for(second, 2)
    assert [e[0] for e in effects] == ["first", "failed", "after", "undo"]
    assert (await a.load(saga_id)).status is SagaStatus.COMPENSATED
    await one.close()
    await two.close()


@pytest.mark.parametrize("mode", ["raise", "cancel"])
async def test_sql_graph_lost_recovery_checkpoint_never_starts_actions(stores, mode):
    a, b = stores
    effects = []
    saga_id = await interrupted_graph_leaf(a, effects)
    snapshot = await b.load(saga_id)
    committed = asyncio.Event()

    class Lost(SqlSagaStore):
        async def save_checkpoint(self, expected, updated):
            await super().save_checkpoint(expected, updated)
            committed.set()
            if mode == "cancel":
                await asyncio.Event().wait()
            raise OSError("private")

    r = graph_leaf_runner(Lost(a._db), effects)
    task = asyncio.create_task(r.recover_leaf_boundary(snapshot, **PREFIX_FLAGS))
    await asyncio.wait_for(committed.wait(), 2)
    if mode == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(EventStoreError, match="outcome unknown") as exc:
            await task
        assert "private" not in str(exc.value)
    saved = await b.load(saga_id)
    assert saved.steps == snapshot.steps
    assert saved.updated_at != snapshot.updated_at
    assert [e[0] for e in effects] == ["first", "failed"]
    await r.close()


async def interrupted_graph_action(store, effects):
    entered, never = asyncio.Event(), asyncio.Event()
    original = graph_leaf_runner(store, effects, wait=(entered, never))
    saga_id = await original.start("graph-leaf", {"x": 9})
    task = next(iter(original._background_tasks))
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await original.close()
    return saga_id


GRAPH_DECISION_FLAGS = {
    "confirm_fenced": True,
    "confirm_compatible": True,
    "confirm_reconciled": True,
    "confirm_outcome_verified": True,
}


@pytest.mark.parametrize("succeeded", [True, False])
async def test_sql_reconcile_interrupted_graph_leaf_then_recover(stores, succeeded):
    a, b = stores
    effects = []
    saga_id = await interrupted_graph_action(a, effects)
    observed = await b.load(saga_id)
    assert list(observed.steps) == ["z-first", "a-failed", "after"]
    assert observed.steps["after"].status.value == "running"
    r = graph_leaf_runner(b, effects)
    assert await r.reconcile_leaf_action(
        observed,
        "after",
        {"verified": [1]},
        succeeded=succeeded,
        error=None if succeeded else "verified failure",
        reconciliation_id="case-graph",
        **GRAPH_DECISION_FLAGS,
    )
    marked = await a.load(saga_id)
    assert marked.steps["after"].reconciliation_id == "case-graph"
    assert marked.steps["after"].output == {"verified": [1]}
    assert not await r.reconcile_leaf_action(
        observed,
        "after",
        {},
        succeeded=succeeded,
        error=None,
        reconciliation_id="another",
        **GRAPH_DECISION_FLAGS,
    )
    await r.recover_leaf_boundary(marked, **PREFIX_FLAGS)
    final = await a.load(saga_id)
    assert final.status is (
        SagaStatus.COMPLETED if succeeded else SagaStatus.COMPENSATED
    )
    assert final.steps["after"].reconciliation_id == "case-graph"
    assert [effect[0] for effect in effects] == (
        ["first", "failed", "after"]
        if succeeded
        else ["first", "failed", "after", "undo"]
    )
    await r.close()


async def test_sql_competing_graph_leaf_decisions(stores):
    a, b = stores
    effects = []
    saga_id = await interrupted_graph_action(a, effects)
    observed = await b.load(saga_id)
    one, two = graph_leaf_runner(a, effects), graph_leaf_runner(b, effects)

    async def decide(r, success):
        return await r.reconcile_leaf_action(
            observed,
            "after",
            {},
            succeeded=success,
            error=None,
            reconciliation_id="case-graph",
            **GRAPH_DECISION_FLAGS,
        )

    results = await asyncio.gather(decide(one, True), decide(two, False))
    assert sorted(results) == [False, True]
    assert (await a.load(saga_id)).steps["after"].reconciliation_id == "case-graph"
    assert [e[0] for e in effects] == ["first", "failed", "after"]
    await one.close()
    await two.close()


@pytest.mark.parametrize("mode", ["raise", "cancel"])
async def test_sql_graph_leaf_decision_lost_reply(stores, mode):
    a, b = stores
    effects = []
    saga_id = await interrupted_graph_action(a, effects)
    observed = await b.load(saga_id)
    committed = asyncio.Event()

    class Lost(SqlSagaStore):
        async def save_checkpoint(self, expected, updated):
            await super().save_checkpoint(expected, updated)
            committed.set()
            if mode == "cancel":
                await asyncio.Event().wait()
            raise OSError("private")

    r = graph_leaf_runner(Lost(a._db), effects)
    task = asyncio.create_task(
        r.reconcile_leaf_action(
            observed,
            "after",
            {},
            succeeded=True,
            error=None,
            reconciliation_id="case-graph",
            **GRAPH_DECISION_FLAGS,
        )
    )
    await asyncio.wait_for(committed.wait(), 2)
    if mode == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(EventStoreError, match="outcome unknown") as exc:
            await task
        assert "private" not in str(exc.value)
    assert (await b.load(saga_id)).steps["after"].reconciliation_id == "case-graph"
    assert [e[0] for e in effects] == ["first", "failed", "after"]
    await r.close()


def graph_compensation_runner(store, effects, *, fail_second=False, wait_first=None):
    class Action:
        def __init__(self, name):
            self.name = name

        async def execute(self, ctx):
            effects.append(("action", self.name))
            if self.name == "end":
                return SagaStepResult.fail("terminal failure")
            return SagaStepResult.Ok({"name": self.name})

        async def compensate(self, ctx):
            effects.append(
                ("undo", self.name, dict(ctx.step_results), dict(ctx.metadata))
            )
            if self.name == "first" and wait_first:
                wait_first[0].set()
                await wait_first[1].wait()
            if self.name == "second" and fail_second:
                return SagaStepResult.fail("bad undo")
            return SagaStepResult.Ok()

    r = SagaOrchestrator(store)
    r.define(
        "graph-undo",
        [
            OrchestratedStep("z-first", Action("first"), next_step="a-second"),
            OrchestratedStep("a-second", Action("second"), next_step="end"),
            OrchestratedStep("end", Action("end")),
        ],
        version="v1",
    )
    return r


async def interrupted_graph_compensation_boundary(store, effects, *, fail_second=False):
    committed = asyncio.Event()

    class Paused(SqlSagaStore):
        async def save_checkpoint(self, expected, updated):
            result = await super().save_checkpoint(expected, updated)
            step = updated.steps.get("a-second")
            if (
                updated.status is SagaStatus.COMPENSATING
                and step
                and step.status.value in ("failed", "compensated")
            ):
                committed.set()
                await asyncio.Event().wait()
            return result

    original = graph_compensation_runner(
        Paused(store._db), effects, fail_second=fail_second
    )
    saga_id = await original.start("graph-undo", {"x": 9})
    task = next(iter(original._background_tasks))
    await asyncio.wait_for(committed.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await original.close()
    return saga_id


@pytest.mark.parametrize("fail_second", [False, True])
async def test_sql_graph_compensation_boundary_after_interruption(stores, fail_second):
    from quadkit.events.sagas import SagaContext

    a, b = stores
    effects = []
    saga_id = await interrupted_graph_compensation_boundary(
        a, effects, fail_second=fail_second
    )
    old = await b.load(saga_id)
    assert list(old.steps) == ["z-first", "a-second", "end"]
    assert old.steps["a-second"].status.value == (
        "failed" if fail_second else "compensated"
    )
    r = graph_compensation_runner(b, effects)
    context = SagaContext(
        saga_id, "graph-undo", {"x": 9}, {"verified": True}, {"meta": 1}
    )
    await r.recover_compensation_boundary(
        old, reconstructed_context=context, **PREFIX_FLAGS
    )
    final = await a.load(saga_id)
    assert final.status is (
        SagaStatus.FAILED if fail_second else SagaStatus.COMPENSATED
    )
    assert final.error == "terminal failure"
    assert effects[-1] == ("undo", "first", {"verified": True}, {"meta": 1})
    assert final.steps["a-second"].status.value == (
        "failed" if fail_second else "compensated"
    )
    with pytest.raises(EventStoreError, match="checkpoint did not match"):
        await r.recover_compensation_boundary(old, **PREFIX_FLAGS)
    await r.close()


async def test_sql_competing_graph_compensation_recoveries(stores):
    a, b = stores
    effects = []
    saga_id = await interrupted_graph_compensation_boundary(a, effects)
    old = await b.load(saga_id)
    entering, release, undo_entered, undo_release = (asyncio.Event() for _ in range(4))

    class Paused(SqlSagaStore):
        async def save_checkpoint(self, expected, updated):
            entering.set()
            await release.wait()
            return await super().save_checkpoint(expected, updated)

    one = graph_compensation_runner(Paused(a._db), effects)
    two = graph_compensation_runner(b, effects, wait_first=(undo_entered, undo_release))
    first = asyncio.create_task(one.recover_compensation_boundary(old, **PREFIX_FLAGS))
    await asyncio.wait_for(entering.wait(), 2)
    second = asyncio.create_task(two.recover_compensation_boundary(old, **PREFIX_FLAGS))
    await asyncio.wait_for(undo_entered.wait(), 2)
    release.set()
    with pytest.raises(EventStoreError, match="checkpoint did not match"):
        await first
    undo_release.set()
    await asyncio.wait_for(second, 2)
    assert [(e[0], e[1]) for e in effects] == [
        ("action", "first"),
        ("action", "second"),
        ("action", "end"),
        ("undo", "second"),
        ("undo", "first"),
    ]
    assert (await a.load(saga_id)).status is SagaStatus.COMPENSATED
    await one.close()
    await two.close()


@pytest.mark.parametrize("mode", ["raise", "cancel"])
async def test_sql_graph_compensation_recovery_lost_checkpoint(stores, mode):
    a, b = stores
    effects = []
    saga_id = await interrupted_graph_compensation_boundary(a, effects)
    old = await b.load(saga_id)
    committed = asyncio.Event()

    class Lost(SqlSagaStore):
        async def save_checkpoint(self, expected, updated):
            await super().save_checkpoint(expected, updated)
            committed.set()
            if mode == "cancel":
                await asyncio.Event().wait()
            raise OSError("private")

    r = graph_compensation_runner(Lost(a._db), effects)
    task = asyncio.create_task(r.recover_compensation_boundary(old, **PREFIX_FLAGS))
    await asyncio.wait_for(committed.wait(), 2)
    if mode == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(EventStoreError, match="outcome unknown") as exc:
            await task
        assert "private" not in str(exc.value)
    saved = await b.load(saga_id)
    assert saved.steps == old.steps
    assert saved.updated_at != old.updated_at
    assert len(effects) == 4
    await r.close()


async def interrupted_graph_inflight_compensation(store, effects):
    entered, never = asyncio.Event(), asyncio.Event()

    class Action:
        def __init__(self, name):
            self.name = name

        async def execute(self, ctx):
            effects.append(("action", self.name))
            if self.name == "end":
                return SagaStepResult.fail("terminal failure")
            return SagaStepResult.Ok({"name": self.name})

        async def compensate(self, ctx):
            effects.append(("undo", self.name))
            if self.name == "second":
                entered.set()
                await never.wait()
            return SagaStepResult.Ok()

    r = SagaOrchestrator(store)
    r.define(
        "graph-undo",
        [
            OrchestratedStep("z-first", Action("first"), next_step="a-second"),
            OrchestratedStep("a-second", Action("second"), next_step="end"),
            OrchestratedStep("end", Action("end")),
        ],
        version="v1",
    )
    saga_id = await r.start("graph-undo", {"x": 9})
    task = next(iter(r._background_tasks))
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await r.close()
    return saga_id


GRAPH_UNDO_DECISION_FLAGS = {
    "confirm_fenced": True,
    "confirm_compatible": True,
    "confirm_reconciled": True,
    "confirm_outcome_verified": True,
}


@pytest.mark.parametrize("succeeded", [False, True])
async def test_sql_reconcile_graph_compensation_then_recover(stores, succeeded):
    a, b = stores
    effects = []
    saga_id = await interrupted_graph_inflight_compensation(a, effects)
    old = await b.load(saga_id)
    assert old.steps["a-second"].status.value == "compensating"
    # Earlier action reconciliation and compensation decisions use distinct labels.
    old.steps["a-second"].reconciliation_id = "action-case"
    await b.save(old)
    old = await b.load(saga_id)
    r = graph_compensation_runner(b, effects)
    assert await r.reconcile_leaf_compensation(
        old,
        "a-second",
        succeeded=succeeded,
        reconciliation_id="undo-case",
        **GRAPH_UNDO_DECISION_FLAGS,
    )
    marked = await a.load(saga_id)
    assert marked.steps["a-second"].compensation_reconciliation_id == "undo-case"
    assert marked.steps["a-second"].reconciliation_id == "action-case"
    assert marked.steps["a-second"].completed_at == old.steps["a-second"].completed_at
    assert marked.steps["a-second"].output == old.steps["a-second"].output
    assert not await r.reconcile_leaf_compensation(
        old,
        "a-second",
        succeeded=succeeded,
        reconciliation_id="undo-case",
        **GRAPH_UNDO_DECISION_FLAGS,
    )
    await r.recover_compensation_boundary(marked, **PREFIX_FLAGS)
    final = await a.load(saga_id)
    assert final.status is (SagaStatus.COMPENSATED if succeeded else SagaStatus.FAILED)
    assert final.steps["a-second"].compensation_reconciliation_id == "undo-case"
    assert effects[-1][0:2] == ("undo", "first")
    assert [e[0:2] for e in effects] == [
        ("action", "first"),
        ("action", "second"),
        ("action", "end"),
        ("undo", "second"),
        ("undo", "first"),
    ]
    await r.close()


async def test_sql_competing_graph_compensation_decisions(stores):
    a, b = stores
    effects = []
    saga_id = await interrupted_graph_inflight_compensation(a, effects)
    old = await b.load(saga_id)
    one, two = (
        graph_compensation_runner(a, effects),
        graph_compensation_runner(b, effects),
    )

    async def decide(r, success):
        return await r.reconcile_leaf_compensation(
            old,
            "a-second",
            succeeded=success,
            reconciliation_id="undo-case",
            **GRAPH_UNDO_DECISION_FLAGS,
        )

    results = await asyncio.gather(decide(one, True), decide(two, False))
    assert sorted(results) == [False, True]
    assert (await a.load(saga_id)).steps[
        "a-second"
    ].compensation_reconciliation_id == "undo-case"
    assert len(effects) == 4
    await one.close()
    await two.close()


@pytest.mark.parametrize("mode", ["raise", "cancel"])
async def test_sql_graph_compensation_decision_lost_reply(stores, mode):
    a, b = stores
    effects = []
    saga_id = await interrupted_graph_inflight_compensation(a, effects)
    old = await b.load(saga_id)
    committed = asyncio.Event()

    class Lost(SqlSagaStore):
        async def save_checkpoint(self, expected, updated):
            await super().save_checkpoint(expected, updated)
            committed.set()
            if mode == "cancel":
                await asyncio.Event().wait()
            raise OSError("private")

    r = graph_compensation_runner(Lost(a._db), effects)
    task = asyncio.create_task(
        r.reconcile_leaf_compensation(
            old,
            "a-second",
            succeeded=False,
            reconciliation_id="undo-case",
            **GRAPH_UNDO_DECISION_FLAGS,
        )
    )
    await asyncio.wait_for(committed.wait(), 2)
    if mode == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(EventStoreError, match="outcome unknown") as exc:
            await task
        assert "private" not in str(exc.value)
    assert (await b.load(saga_id)).steps[
        "a-second"
    ].compensation_reconciliation_id == "undo-case"
    assert len(effects) == 4
    await r.close()


def routed_graph_compensation_runner(
    store, effects, *, ambiguous=False, fail_undo=True
):
    class Action:
        def __init__(self, name):
            self.name = name

        async def execute(self, ctx):
            effects.append(("action", self.name))
            if self.name == "branch":
                # Same generic text as an unsuccessful compensation, deliberately.
                return SagaStepResult.fail("Saga compensation failed")
            if self.name == "end":
                return SagaStepResult.fail("terminal failure")
            return SagaStepResult.Ok({"result": self.name})

        async def compensate(self, ctx):
            effects.append(("undo", self.name, dict(ctx.step_results)))
            if self.name == "second" and fail_undo:
                return SagaStepResult.fail("failed")
            return SagaStepResult.Ok()

    r = SagaOrchestrator(store)
    r.define(
        "routed-graph-undo",
        [
            OrchestratedStep("first", Action("first"), next_step="branch"),
            OrchestratedStep(
                "branch", Action("branch"), next_step="unused", on_failure="second"
            ),
            OrchestratedStep(
                "second",
                Action("second"),
                next_step="end",
                on_failure="end" if ambiguous else None,
            ),
            OrchestratedStep("end", Action("end")),
            OrchestratedStep("unused", Action("unused")),
        ],
        version="v1",
    )
    return r


async def interrupted_routed_graph_compensation(store, effects, *, ambiguous=False):
    committed = asyncio.Event()

    class Paused(SqlSagaStore):
        async def save_checkpoint(self, expected, updated):
            result = await super().save_checkpoint(expected, updated)
            state = updated.steps.get("second")
            if (
                updated.status is SagaStatus.COMPENSATING
                and state
                and state.status.value == "failed"
            ):
                committed.set()
                await asyncio.Event().wait()
            return result

    r = routed_graph_compensation_runner(
        Paused(store._db), effects, ambiguous=ambiguous
    )
    saga_id = await r.start("routed-graph-undo")
    task = next(iter(r._background_tasks))
    await asyncio.wait_for(committed.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await r.close()
    return saga_id


@pytest.mark.parametrize("ambiguous", [False, True])
async def test_sql_routed_graph_compensation_recovery_or_ambiguous_refusal(
    stores, ambiguous
):
    a, b = stores
    effects = []
    saga_id = await interrupted_routed_graph_compensation(
        a, effects, ambiguous=ambiguous
    )
    old = await b.load(saga_id)
    assert list(old.steps) == ["first", "branch", "second", "end"]
    assert (
        old.steps["branch"].error
        == old.steps["second"].error
        == "Saga compensation failed"
    )
    assert old.steps["second"].compensation_reconciliation_id is None
    r = routed_graph_compensation_runner(b, effects, ambiguous=ambiguous)
    if ambiguous:
        with pytest.raises(
            EventStoreError, match="Invalid graph compensation-boundary"
        ):
            await r.recover_compensation_boundary(old, **PREFIX_FLAGS)
        assert len(effects) == 5
        assert (await a.load(saga_id)).status is SagaStatus.COMPENSATING
    else:
        await r.recover_compensation_boundary(old, **PREFIX_FLAGS)
        saved = await a.load(saga_id)
        assert saved.status is SagaStatus.FAILED
        assert effects[-1] == (
            "undo",
            "first",
            {"first": {"result": "first"}, "second": {"result": "second"}},
        )
        assert saved.steps["branch"].status.value == "failed"
        assert saved.steps["second"].status.value == "failed"
    await r.close()
