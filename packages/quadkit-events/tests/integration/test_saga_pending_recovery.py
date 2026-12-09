"""Manual pending recovery with actual SQLite and PostgreSQL commits."""

# ruff: noqa: D103

import asyncio
from copy import deepcopy
from datetime import datetime, timedelta
import os
from uuid import uuid4

import pytest
import pytest_asyncio

from quadkit.events.exceptions import EventStoreError
from quadkit.events.sagas import abandon_interrupted
from quadkit.events.sagas.base import SagaBase, saga_step
from quadkit.events.sagas.context import SagaStepResult
from quadkit.events.sagas.manager import SagaManagerProtocol
from quadkit.events.sagas.sql import SqlSagaStore
from quadkit.events.sagas.types import (
    SagaRecord,
    SagaStatus,
    SagaStepRecord,
    SagaStepStatus,
)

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
        schema = f"saga_recovery_{uuid4().hex}"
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


def flags():
    return {"confirm_fenced": True, "confirm_compatible": True}


def saga(calls):
    class RecoverySaga(SagaBase):
        name = "order"

        @saga_step("process", max_retries=0)
        async def process(self, ctx):
            calls.append(ctx.data["order"])
            return SagaStepResult.Ok({"accepted": True})

    return RecoverySaga


async def test_pending_after_committed_admission_cancellation_can_recover(stores):
    a, b = stores
    committed = asyncio.Event()

    class LostAdmission(SqlSagaStore):
        async def create(self, record):
            await super().create(record)
            committed.set()
            await asyncio.Event().wait()

    calls = []
    old = SagaManagerProtocol(LostAdmission(a._db))
    old.register(saga(calls))
    start = asyncio.create_task(old.start("order", {"order": 42}, saga_id="id"))
    await asyncio.wait_for(committed.wait(), 2)
    start.cancel()
    with pytest.raises(asyncio.CancelledError):
        await start
    assert (await b.load("id")).status is SagaStatus.PENDING
    recovered = SagaManagerProtocol(b)
    recovered.register(saga(calls))
    await recovered.recover_pending("id", **flags())
    assert calls == [42]
    record = await a.load("id")
    assert record.status is SagaStatus.COMPLETED
    assert record.steps["process"].output == {"accepted": True}


@pytest.mark.parametrize("mode", ["raise", "cancel"])
async def test_running_commit_without_ack_refuses_recovery(stores, mode):
    a, b = stores
    await a.create(SagaRecord("id", "order", data={"order": 7}))
    committed = asyncio.Event()

    class LostRunning(SqlSagaStore):
        async def claim_pending(self, record):
            await super().claim_pending(record)
            if mode == "cancel":
                committed.set()
                await asyncio.Event().wait()
            raise RuntimeError("lost response")

    calls = []
    manager = SagaManagerProtocol(LostRunning(a._db))
    manager.register(saga(calls))
    task = asyncio.create_task(manager.recover_pending("id", **flags()))
    if mode == "cancel":
        await asyncio.wait_for(committed.wait(), 2)
        task.cancel()
    with pytest.raises(asyncio.CancelledError if mode == "cancel" else EventStoreError):
        await task
    assert calls == []
    assert (await b.load("id")).status is SagaStatus.RUNNING
    another = SagaManagerProtocol(b)
    another.register(saga(calls))
    with pytest.raises(EventStoreError, match="not pristine pending"):
        await another.recover_pending("id", **flags())


async def test_two_cooperating_managers_claim_one_pending_record(stores):
    a, b = stores
    await a.create(SagaRecord("id", "order", data={"order": 42}))
    both_loaded = asyncio.Event()
    count = 0

    class Unfenced(SqlSagaStore):
        async def load(self, saga_id):
            nonlocal count
            record = await super().load(saga_id)
            count += 1
            if count == 2:
                both_loaded.set()
            await both_loaded.wait()
            return record

    calls = []
    one, two = (
        SagaManagerProtocol(Unfenced(a._db)),
        SagaManagerProtocol(Unfenced(b._db)),
    )
    one.register(saga(calls))
    two.register(saga(calls))
    results = await asyncio.wait_for(
        asyncio.gather(
            one.recover_pending("id", **flags()),
            two.recover_pending("id", **flags()),
            return_exceptions=True,
        ),
        3,
    )
    assert sum(result is None for result in results) == 1
    assert sum(isinstance(result, EventStoreError) for result in results) == 1
    assert calls == [42]
    assert (await a.load("id")).status is SagaStatus.COMPLETED


async def test_stale_snapshot_cannot_claim_changed_pending_record(stores):
    a, b = stores
    await a.create(SagaRecord("id", "order", data={"order": 1}))
    stale = await a.load("id")
    newer = await b.load("id")
    newer.data["order"] = 2
    await b.save(newer)
    assert await a.claim_pending(stale) is False
    assert (await b.load("id")).status is SagaStatus.PENDING
    assert await b.claim_pending(await b.load("id")) is True
    observed = await a.load("id")
    assert observed.status is SagaStatus.RUNNING
    assert observed.data == {"order": 2}


async def test_outer_transaction_cannot_claim_then_roll_back(stores):
    a, b = stores
    await a.create(SagaRecord("id", "order", data={"order": 1}))
    expected = await a.load("id")
    await a._db.begin_transaction()
    try:
        with pytest.raises(EventStoreError, match="idle transaction"):
            await a.claim_pending(expected)
        assert (await b.load("id")).status is SagaStatus.PENDING
    finally:
        await a._db.rollback_transaction()
    assert (await b.load("id")).status is SagaStatus.PENDING
    assert await b.claim_pending(await b.load("id")) is True


async def test_recovery_wins_race_with_inflight_admission(stores):
    a, b = stores
    created, release = asyncio.Event(), asyncio.Event()

    class PausedCreate(SqlSagaStore):
        async def create(self, record):
            result = await super().create(record)
            created.set()
            await release.wait()
            return result

    calls = []
    first = SagaManagerProtocol(PausedCreate(a._db))
    second = SagaManagerProtocol(b)
    first.register(saga(calls))
    second.register(saga(calls))
    admitted = asyncio.create_task(first.start("order", {"order": 1}, saga_id="id"))
    await asyncio.wait_for(created.wait(), 2)
    # This intentionally violates the external-fencing precondition to exercise
    # cooperation; the claim itself prevents this particular duplicate.
    await second.recover_pending("id", **flags())
    release.set()
    assert await admitted == "id"
    background = tuple(first._background_tasks)
    result = await asyncio.gather(*background, return_exceptions=True)
    assert len(result) == 1
    assert isinstance(result[0], EventStoreError)
    assert calls == [1]
    assert (await b.load("id")).status is SagaStatus.COMPLETED


async def test_noncanonical_legacy_json_fails_claim_until_reconciled(stores):
    a, b = stores
    await a.create(SagaRecord("id", "order", data={"order": 1}))
    await a._db.execute(
        a._sql("UPDATE saga_records SET data = ? WHERE saga_id = ?"),
        ['{ "order" : 1 }', "id"],
    )
    calls = []
    manager = SagaManagerProtocol(b)
    manager.register(saga(calls))
    with pytest.raises(EventStoreError, match="claim did not match"):
        await manager.recover_pending("id", **flags())
    assert calls == []
    record = await a.load("id")
    assert record.status is SagaStatus.PENDING
    # This is only safe after the operator has externally fenced all writers
    # and verified the provenance, state, and effects of this specific record.
    await a.save(record)
    await manager.recover_pending("id", **flags())
    assert calls == [1]


def graph_saga(store, calls):
    from quadkit.events.sagas.orchestrator import OrchestratedStep, SagaOrchestrator

    class Action:
        async def execute(self, ctx):
            calls.append(ctx.data["order"])
            return SagaStepResult.Ok({"accepted": True})

        async def compensate(self, ctx):
            return SagaStepResult.Ok()

    runner = SagaOrchestrator(store)
    runner.define("order", [OrchestratedStep("process", Action())])
    return runner


async def test_graph_recovers_pending_admission_after_committed_cancellation(stores):
    a, b = stores
    committed = asyncio.Event()

    class LostAdmission(SqlSagaStore):
        async def create(self, record):
            await super().create(record)
            committed.set()
            await asyncio.Event().wait()

    calls = []
    old = graph_saga(LostAdmission(a._db), calls)
    start = asyncio.create_task(old.start("order", {"order": 42}))
    await asyncio.wait_for(committed.wait(), 2)
    records = await b.list_by_name("order")
    assert len(records) == 1
    saga_id = records[0].saga_id
    start.cancel()
    with pytest.raises(asyncio.CancelledError):
        await start
    await old.close()
    restored = graph_saga(b, calls)
    await restored.recover_pending(saga_id, **flags())
    await restored.close()
    assert calls == [42]
    record = await a.load(saga_id)
    assert record.status is SagaStatus.COMPLETED
    assert record.steps["process"].output == {"accepted": True}


async def test_graph_and_sequential_competition_only_one_claims(stores):
    a, b = stores
    await a.create(SagaRecord("id", "order", data={"order": 42}))
    both_loaded = asyncio.Event()
    count = 0

    class DelayedLoad(SqlSagaStore):
        async def load(self, saga_id):
            nonlocal count
            record = await super().load(saga_id)
            count += 1
            if count == 2:
                both_loaded.set()
            await both_loaded.wait()
            return record

    calls = []
    graph = graph_saga(DelayedLoad(a._db), calls)
    sequential = SagaManagerProtocol(DelayedLoad(b._db))
    sequential.register(saga(calls))
    # False attestations deliberately violate the documented provenance and
    # fencing requirements; CAS prevents simultaneous admission, not misuse.
    results = await asyncio.wait_for(
        asyncio.gather(
            graph.recover_pending("id", **flags()),
            sequential.recover_pending("id", **flags()),
            return_exceptions=True,
        ),
        3,
    )
    assert sum(result is None for result in results) == 1
    assert sum(isinstance(result, EventStoreError) for result in results) == 1
    assert calls == [42]
    await graph.close()
    await sequential.close()
    assert (await a.load("id")).status is SagaStatus.COMPLETED


@pytest.mark.parametrize("mode", ["raise", "cancel"])
async def test_graph_lost_claim_ack_refuses_recovery(stores, mode):
    a, b = stores
    await a.create(SagaRecord("id", "order", data={"order": 7}))
    committed = asyncio.Event()

    class LostClaim(SqlSagaStore):
        async def claim_pending(self, record):
            await super().claim_pending(record)
            committed.set()
            if mode == "cancel":
                await asyncio.Event().wait()
            raise RuntimeError("private response")

    calls = []
    runner = graph_saga(LostClaim(a._db), calls)
    task = asyncio.create_task(runner.recover_pending("id", **flags()))
    await asyncio.wait_for(committed.wait(), 2)
    if mode == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(EventStoreError, match="outcome unknown") as error:
            await task
        assert "private response" not in str(error.value)
    assert (await b.load("id")).status is SagaStatus.RUNNING
    other = graph_saga(b, calls)
    with pytest.raises(EventStoreError, match="not pristine"):
        await other.recover_pending("id", **flags())
    assert calls == []
    await runner.close()
    await other.close()


def abandon_flags():
    return {"confirm_fenced": True, "confirm_reconciled": True}


@pytest.mark.parametrize("status", [SagaStatus.RUNNING, SagaStatus.COMPENSATING])
@pytest.mark.parametrize("error", [None, "original error"])
async def test_abandon_interrupted_snapshot_has_one_winner(stores, status, error):
    a, b = stores
    original = SagaRecord(
        "id",
        "order",
        status=status,
        data={"order": 42},
        error=error,
        steps={
            "process": SagaStepRecord(
                "process", status=SagaStepStatus.COMPLETED, output={"ok": True}
            )
        },
    )
    await a.create(original)
    snapshot = await a.load("id")
    results = await asyncio.gather(
        abandon_interrupted(a, snapshot, **abandon_flags()),
        abandon_interrupted(b, snapshot, **abandon_flags()),
    )
    assert sorted(results) == [False, True]
    after = await b.load("id")
    assert after.status is SagaStatus.FAILED
    assert after.completed_at is not None
    assert after.data == snapshot.data
    assert after.steps == snapshot.steps
    assert after.error == error
    assert snapshot.status is status


async def test_abandon_stale_snapshot_and_outer_transaction_refused(stores):
    a, b = stores
    await a.create(SagaRecord("id", "order", status=SagaStatus.RUNNING, data={"x": 1}))
    expected = await a.load("id")
    newer = await b.load("id")
    newer.data["x"] = 2
    await b.save(newer)
    assert await abandon_interrupted(a, expected, **abandon_flags()) is False
    expected = await a.load("id")
    await a._db.begin_transaction()
    try:
        with pytest.raises(EventStoreError, match="idle transaction"):
            await a.mark_interrupted_failed(expected)
        assert (await b.load("id")).status is SagaStatus.RUNNING
    finally:
        await a._db.rollback_transaction()
    assert await abandon_interrupted(b, expected, **abandon_flags()) is True


@pytest.mark.parametrize("mode", ["raise", "cancel"])
async def test_abandon_commit_before_lost_ack(stores, mode):
    a, b = stores
    await a.create(SagaRecord("id", "order", status=SagaStatus.COMPENSATING))
    expected = await a.load("id")
    committed = asyncio.Event()

    class LostAbandon(SqlSagaStore):
        async def mark_interrupted_failed(self, snapshot):
            assert await super().mark_interrupted_failed(snapshot)
            committed.set()
            if mode == "cancel":
                await asyncio.Event().wait()
            raise OSError("private")

    task = asyncio.create_task(
        abandon_interrupted(LostAbandon(a._db), expected, **abandon_flags())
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
    assert (await b.load("id")).status is SagaStatus.FAILED
    assert not await abandon_interrupted(b, expected, **abandon_flags())


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("saga_name", "changed"),
        ("status", "compensating"),
        ("data", '{"x":true}'),
        ("steps", '{"s":{"step_name":"s","status":"pending"}}'),
        ("error", "changed"),
        ("completed_at", datetime(2020, 1, 1)),
    ],
)
async def test_abandon_sql_compares_state_even_without_updated_timestamp(
    stores, field, value
):
    a, b = stores
    await a.create(SagaRecord("id", "order", status=SagaStatus.RUNNING, data={"x": 1}))
    expected = await a.load("id")
    # Explicit direct mutation simulates a non-cooperating writer and retains
    # updated_at to isolate the comparison of each individual column.
    await b._db.execute(
        b._sql(f"UPDATE saga_records SET {field} = ? WHERE saga_id = ?"), [value, "id"]
    )
    assert await abandon_interrupted(a, expected, **abandon_flags()) is False


async def test_abandon_does_not_fence_old_writer(stores):
    a, b = stores
    await a.create(SagaRecord("id", "order", status=SagaStatus.RUNNING))
    snapshot = await a.load("id")
    stale_writer = await b.load("id")
    # False attestation demonstrates why the old writer must stay fenced.
    assert await abandon_interrupted(a, snapshot, **abandon_flags()) is True
    stale_writer.status = SagaStatus.COMPLETED
    await b.save(stale_writer)
    assert (await a.load("id")).status is SagaStatus.COMPLETED


async def test_cancelled_running_saga_requires_manual_reconciliation_before_abandon(
    stores,
):
    a, b = stores
    entered = asyncio.Event()
    effects = []

    class Interrupted(SagaBase):
        name = "order"

        @saga_step("process", max_retries=0)
        async def process(self, ctx):
            effects.append("external effect")
            entered.set()
            await asyncio.Event().wait()
            return SagaStepResult.Ok()

    runner = SagaManagerProtocol(a)
    runner.register(Interrupted)
    await runner.start("order", saga_id="id")
    await asyncio.wait_for(entered.wait(), 2)
    await runner.close(cancel=True)
    snapshot = await b.load("id")
    assert snapshot.status is SagaStatus.RUNNING
    # A real operator must first reconcile the effect; the flags are assertions.
    assert await abandon_interrupted(b, snapshot, **abandon_flags())
    result = await a.load("id")
    assert result.status is SagaStatus.FAILED
    assert result.steps["process"].status is SagaStepStatus.RUNNING
    assert result.steps["process"].attempts == 1
    assert effects == ["external effect"]


async def test_abandon_fails_closed_for_noncanonical_legacy_json(stores):
    a, b = stores
    await a.create(SagaRecord("id", "order", status=SagaStatus.RUNNING, data={"x": 1}))
    await a._db.execute(
        a._sql("UPDATE saga_records SET data = ? WHERE saga_id = ?"),
        ['{ "x": 1 }', "id"],
    )
    expected = await b.load("id")
    assert not await abandon_interrupted(b, expected, **abandon_flags())
    assert (await a.load("id")).status is SagaStatus.RUNNING
    # Normalization requires prior fencing/reconciliation, not a blind retry.
    await b.save(expected)
    assert await abandon_interrupted(a, await a.load("id"), **abandon_flags())


async def test_abandon_missing_record_is_mismatch(stores):
    a, _ = stores
    assert not await abandon_interrupted(
        a, SagaRecord("missing", "order", status=SagaStatus.RUNNING), **abandon_flags()
    )


@pytest.mark.parametrize("kind", ["sequential", "graph"])
@pytest.mark.parametrize("change", ["data", "name", "created"])
async def test_start_refuses_sql_record_changed_after_committed_admission(
    stores, kind, change
):
    a, b = stores
    created, resume_create, loading, resume_load = (asyncio.Event() for _ in range(4))

    class Delayed(SqlSagaStore):
        async def create(self, record):
            result = await super().create(record)
            created.set()
            await resume_create.wait()
            return result

        async def load(self, saga_id):
            loading.set()
            await resume_load.wait()
            return await super().load(saga_id)

    calls = []
    if kind == "graph":
        instance = graph_saga(Delayed(a._db), calls)
    else:
        instance = SagaManagerProtocol(Delayed(a._db))
        instance.register(saga(calls))
    start = asyncio.create_task(instance.start("order", {"order": 42}))
    await asyncio.wait_for(created.wait(), 2)
    records = await b.list_by_name("order")
    assert len(records) == 1
    changed = records[0]
    if change == "data":
        changed.data["order"] = 43
    elif change == "name":
        changed.saga_name = "other"
    else:
        # save intentionally preserves created_at; simulate a direct writer.
        new_date = changed.created_at + timedelta(seconds=1)
        await b._db.execute(
            b._sql("UPDATE saga_records SET created_at = ? WHERE saga_id = ?"),
            [new_date, changed.saga_id],
        )
    if change != "created":
        await b.save(changed)
    resume_create.set()
    await start
    await asyncio.wait_for(loading.wait(), 2)
    task = next(iter(instance._background_tasks))
    resume_load.set()
    with pytest.raises(EventStoreError, match=r"identity|admission"):
        await task
    await instance.close()
    assert calls == []
    assert (await b.load(changed.saga_id)).status is SagaStatus.PENDING


@pytest.mark.parametrize("kind", ["sequential", "graph"])
async def test_sql_versioned_provenance_recovery_and_mismatch(stores, kind):
    a, b = stores
    await a.create(
        SagaRecord(
            "id", "order", data={"order": 42}, runner_kind=kind, definition_version="v1"
        )
    )
    calls = []
    if kind == "sequential":
        r = SagaManagerProtocol(b)
        r.register(saga(calls), version="v2")
    else:
        r = graph_saga(b, calls)
        r.define("order", list_of_graph_steps(calls), version="v2")
    with pytest.raises(EventStoreError, match="definition version"):
        await r.recover_pending("id", **flags())
    assert (await a.load("id")).status is SagaStatus.PENDING
    if kind == "sequential":
        r.register(saga(calls), version="v1")
    else:
        r.define("order", list_of_graph_steps(calls), version="v1")
    await r.recover_pending("id", **flags())
    await r.close()
    assert calls == [42]
    record = await a.load("id")
    assert record.status is SagaStatus.COMPLETED
    assert record.runner_kind == kind
    assert record.definition_version == "v1"


def list_of_graph_steps(calls):
    from quadkit.events.sagas.orchestrator import OrchestratedStep

    class Action:
        async def execute(self, ctx):
            calls.append(ctx.data["order"])
            return SagaStepResult.Ok()

        async def compensate(self, ctx):
            return SagaStepResult.Ok()

    return [OrchestratedStep("process", Action())]


@pytest.mark.parametrize(
    ("field", "value"), [("runner_kind", "graph"), ("definition_version", "v2")]
)
async def test_sql_cas_checks_changed_provenance(stores, field, value):
    a, b = stores
    await a.create(
        SagaRecord(
            "id",
            "order",
            status=SagaStatus.PENDING,
            runner_kind="sequential",
            definition_version="v1",
        )
    )
    expected = await a.load("id")
    await b._db.execute(
        b._sql(f"UPDATE saga_records SET {field} = ? WHERE saga_id = ?"), [value, "id"]
    )
    assert not await a.claim_pending(expected)
    await b._db.execute(
        b._sql("UPDATE saga_records SET status = ? WHERE saga_id = ?"),
        ["running", "id"],
    )
    expected.status = SagaStatus.RUNNING
    assert not await abandon_interrupted(a, expected, **abandon_flags())


async def test_legacy_schema_migration_keeps_provenance_unknown(stores):
    a, b = stores
    await a._db.execute("DROP TABLE saga_records", [])
    await a._db.execute(
        "CREATE TABLE saga_records (saga_id VARCHAR(255) PRIMARY KEY, saga_name VARCHAR(255) NOT NULL, "
        "status VARCHAR(50) NOT NULL, data TEXT NOT NULL, steps TEXT NOT NULL, "
        "created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP, "
        "updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP, completed_at TIMESTAMP, error TEXT)",
        [],
    )
    await a._db.execute(
        a._sql(
            "INSERT INTO saga_records (saga_id, saga_name, status, data, steps) VALUES (?, ?, ?, ?, ?)"
        ),
        ["id", "order", "pending", '{"order":42}', "{}"],
    )
    # Initialization detects but does not migrate the old table.
    with pytest.raises(EventStoreError, match="provenance migration"):
        await a.initialize()
    with pytest.raises(EventStoreError, match="Invalid saga database record"):
        await a.load("id")
    await a._db.execute(
        "ALTER TABLE saga_records ADD COLUMN runner_kind VARCHAR(16)", []
    )
    await a._db.execute(
        "ALTER TABLE saga_records ADD COLUMN definition_version VARCHAR(128)", []
    )
    await a.initialize()
    legacy = await b.load("id")
    assert legacy.runner_kind is None
    assert legacy.definition_version is None
    calls = []
    r = SagaManagerProtocol(b)
    r.register(saga(calls), version="v2")
    await r.recover_pending("id", **flags())
    await r.close()
    observed = await a.load("id")
    assert observed.status is SagaStatus.COMPLETED
    assert observed.runner_kind is None
    assert observed.definition_version is None
    assert calls == [42]


async def test_sql_legacy_snapshot_cannot_claim_after_tagging(stores):
    a, b = stores
    await a.create(SagaRecord("id", "order"))
    expected = await a.load("id")
    await b._db.execute(
        b._sql(
            "UPDATE saga_records SET runner_kind = ?, definition_version = ? WHERE saga_id = ?"
        ),
        ["sequential", "v1", "id"],
    )
    assert not await a.claim_pending(expected)
    await b._db.execute(
        b._sql("UPDATE saga_records SET status = ? WHERE saga_id = ?"),
        ["running", "id"],
    )
    expected.status = SagaStatus.RUNNING
    assert not await abandon_interrupted(a, expected, **abandon_flags())


async def test_sql_pending_recovery_rejects_other_runner_kind(stores):
    a, b = stores
    await a.create(
        SagaRecord("id", "order", runner_kind="graph", definition_version="v1")
    )
    calls = []
    r = SagaManagerProtocol(b)
    r.register(saga(calls), version="v1")
    with pytest.raises(EventStoreError, match="runner kind"):
        await r.recover_pending("id", **flags())
    assert (await a.load("id")).status is SagaStatus.PENDING
    assert calls == []
    await r.close()


def successor(expected, status=None):
    following = deepcopy(expected)
    following.status = status or expected.status
    following.updated_at += timedelta(microseconds=1)
    return following


@pytest.mark.parametrize("status", [SagaStatus.RUNNING, SagaStatus.COMPENSATING])
@pytest.mark.parametrize("error", [None, "prior error"])
async def test_sql_checkpoint_competition_and_subsequent_terminal_write(
    stores, status, error
):
    a, b = stores
    await a.create(
        SagaRecord(
            "id",
            "order",
            status=status,
            data={"x": 1},
            error=error,
            runner_kind="graph",
            definition_version="v1",
        )
    )
    prior = await a.load("id")
    first = successor(prior)
    first.steps["step"] = SagaStepRecord(
        "step", status=SagaStepStatus.COMPLETED, output={"x": True}
    )
    outcomes = await asyncio.gather(
        a.save_checkpoint(prior, first), b.save_checkpoint(prior, first)
    )
    assert sorted(outcomes) == [False, True]
    observed = await b.load("id")
    assert observed == first
    final = successor(
        observed,
        SagaStatus.COMPLETED
        if status is SagaStatus.RUNNING
        else SagaStatus.COMPENSATED,
    )
    assert await a.save_checkpoint(observed, final)
    assert (await b.load("id")).status is final.status
    assert not await b.save_checkpoint(prior, first)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("saga_name", "changed"),
        ("status", "compensating"),
        ("data", '{"x":true}'),
        ("steps", '{"s":{"step_name":"s","status":"pending"}}'),
        ("error", "changed"),
        ("runner_kind", "graph"),
        ("definition_version", "v2"),
        ("completed_at", datetime(2020, 1, 1)),
    ],
)
async def test_sql_checkpoint_compares_each_column_without_timestamp_change(
    stores, field, value
):
    a, b = stores
    await a.create(
        SagaRecord(
            "id",
            "order",
            status=SagaStatus.RUNNING,
            data={"x": 1},
            runner_kind="sequential",
            definition_version="v1",
        )
    )
    prior = await a.load("id")
    await b._db.execute(
        b._sql(f"UPDATE saga_records SET {field} = ? WHERE saga_id = ?"), [value, "id"]
    )
    assert not await a.save_checkpoint(prior, successor(prior))


async def test_sql_abandon_blocks_stale_conditional_checkpoint(stores):
    a, b = stores
    await a.create(
        SagaRecord("id", "order", status=SagaStatus.RUNNING, runner_kind="sequential")
    )
    prior = await a.load("id")
    assert await abandon_interrupted(b, prior, **abandon_flags())
    assert not await a.save_checkpoint(prior, successor(prior, SagaStatus.COMPLETED))
    assert (await b.load("id")).status is SagaStatus.FAILED


async def test_sql_checkpoint_refuses_outer_transaction_and_missing_row(stores):
    a, b = stores
    await a.create(SagaRecord("id", "order", status=SagaStatus.RUNNING))
    prior = await a.load("id")
    await a._db.begin_transaction()
    try:
        with pytest.raises(EventStoreError, match="idle transaction"):
            await a.save_checkpoint(prior, successor(prior))
    finally:
        await a._db.rollback_transaction()
    assert await b.delete("id")
    assert not await a.save_checkpoint(prior, successor(prior))
    assert await b.load("id") is None


@pytest.mark.parametrize("mode", ["raise", "cancel"])
async def test_sql_checkpoint_commit_before_lost_ack(stores, mode):
    a, b = stores
    await a.create(SagaRecord("id", "order", status=SagaStatus.RUNNING))
    prior = await a.load("id")
    following = successor(prior)
    following.data["x"] = 1
    committed = asyncio.Event()
    execute = a._db.execute

    async def lost_reply(sql, params):
        await execute(sql, params)
        committed.set()
        if mode == "cancel":
            await asyncio.Event().wait()
        raise OSError("lost private reply")

    a._db.execute = lost_reply
    try:
        task = asyncio.create_task(a.save_checkpoint(prior, following))
        await asyncio.wait_for(committed.wait(), 2)
        if mode == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(EventStoreError, match="outcome unknown") as exc:
                await task
            assert "private" not in str(exc.value)
    finally:
        a._db.execute = execute
    assert (await b.load("id")).data == {"x": 1}
    assert not await b.save_checkpoint(prior, following)
