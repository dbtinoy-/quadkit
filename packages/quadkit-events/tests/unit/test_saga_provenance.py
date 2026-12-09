"""Runner kind and application-managed version labels for pending recovery."""

# ruff: noqa: D103

import asyncio
from unittest.mock import AsyncMock

import pytest

from quadkit.events.exceptions import EventStoreError
from quadkit.events.sagas import (
    SagaBase,
    SagaManagerProtocol,
    SagaRecord,
    SagaStatus,
    SagaStepResult,
    abandon_interrupted,
    saga_step,
)
from quadkit.events.sagas.orchestrator import OrchestratedStep, SagaOrchestrator
from quadkit.events.sagas.store import InMemorySagaStore

pytestmark = pytest.mark.asyncio


def flags():
    return {"confirm_fenced": True, "confirm_compatible": True}


def make(kind, store, calls, version=None):
    class Saga(SagaBase):
        name = "s"

        @saga_step("run", max_retries=0)
        async def run(self, ctx):
            calls.append("seq")
            return SagaStepResult.Ok()

    class Action:
        async def execute(self, ctx):
            calls.append("graph")
            return SagaStepResult.Ok()

        async def compensate(self, ctx):
            return SagaStepResult.Ok()

    if kind == "sequential":
        r = SagaManagerProtocol(store)
        r.register(Saga, version=version)
    else:
        r = SagaOrchestrator(store)
        r.define("s", [OrchestratedStep("run", Action())], version=version)
    return r


@pytest.mark.parametrize("kind", ["sequential", "graph"])
@pytest.mark.parametrize("version", [None, "release-1"])
async def test_start_records_kind_and_version(kind, version):
    store = InMemorySagaStore()
    runner = make(kind, store, [], version)
    saga_id = await runner.start("s")
    await runner.close()
    stored = await store.load(saga_id)
    assert stored.runner_kind == kind
    assert stored.definition_version == version
    assert stored.status is SagaStatus.COMPLETED


@pytest.mark.parametrize("kind", ["sequential", "graph"])
@pytest.mark.parametrize("bad", [True, 0, "", " ", "x" * 129, "\ud800"])
async def test_invalid_versions_do_not_replace_definition(kind, bad):
    store = InMemorySagaStore()
    calls = []
    r = make(kind, store, calls, "v1")
    if kind == "sequential":

        class Different(SagaBase):
            name = "s"

        with pytest.raises(ValueError, match="version"):
            r.register(Different, version=bad)
    else:
        with pytest.raises(ValueError, match="version"):
            r.define("s", [], version=bad)
    saga_id = await r.start("s")
    await r.close()
    assert calls == ["seq" if kind == "sequential" else "graph"]
    assert (await store.load(saga_id)).definition_version == "v1"


@pytest.mark.parametrize("kind", ["sequential", "graph"])
@pytest.mark.parametrize("other", ["wrong-kind", "wrong-version", "missing-version"])
async def test_incompatible_provenance_never_claims(kind, other):
    store = InMemorySagaStore()
    stored_kind = (
        ("graph" if kind == "sequential" else "sequential")
        if other == "wrong-kind"
        else kind
    )
    await store.create(
        SagaRecord("id", "s", runner_kind=stored_kind, definition_version="v1")
    )
    store.claim_pending = AsyncMock(wraps=store.claim_pending)
    r = make(
        kind,
        store,
        [],
        None
        if other == "missing-version"
        else "v2"
        if other == "wrong-version"
        else "v1",
    )
    with pytest.raises(EventStoreError, match="does not match"):
        await r.recover_pending("id", **flags())
    store.claim_pending.assert_not_awaited()
    assert (await store.load("id")).status is SagaStatus.PENDING
    await r.close()


@pytest.mark.parametrize("kind", ["sequential", "graph"])
@pytest.mark.parametrize(
    ("stored_kind", "stored_version", "registered"),
    [(None, None, "v2"), ("same", None, "v2"), ("same", "v1", "v1")],
)
async def test_legacy_unversioned_and_matching_labels_recover(
    kind, stored_kind, stored_version, registered
):
    store = InMemorySagaStore()
    await store.create(
        SagaRecord(
            "id",
            "s",
            runner_kind=kind if stored_kind else None,
            definition_version=stored_version,
        )
    )
    calls = []
    r = make(kind, store, calls, registered)
    await r.recover_pending("id", **flags())
    assert calls == ["seq" if kind == "sequential" else "graph"]
    assert (await store.load("id")).status is SagaStatus.COMPLETED
    await r.close()


@pytest.mark.parametrize("kind", ["sequential", "graph"])
@pytest.mark.parametrize("field", ["runner_kind", "definition_version"])
async def test_changed_metadata_after_admission_does_not_run(kind, field):
    class Altered(InMemorySagaStore):
        async def create(self, record):
            result = await super().create(record)
            if field == "runner_kind":
                self._records[record.saga_id].runner_kind = (
                    "graph" if kind == "sequential" else "sequential"
                )
            else:
                self._records[record.saga_id].definition_version = "other"
            return result

    store = Altered()
    calls = []
    r = make(kind, store, calls, "v1")
    await r.start("s")
    task = next(iter(r._background_tasks))
    with pytest.raises(EventStoreError, match="admission"):
        await task
    assert not calls
    await r.close()


@pytest.mark.parametrize("field", ["runner_kind", "definition_version"])
async def test_memory_claim_and_abandon_compare_metadata(field):
    store = InMemorySagaStore()
    await store.create(
        SagaRecord("id", "s", runner_kind="sequential", definition_version="v1")
    )
    expected = await store.load("id")
    setattr(store._records["id"], field, "graph" if field == "runner_kind" else "v2")
    assert not await store.claim_pending(expected)
    store._records["id"].status = SagaStatus.RUNNING
    expected.status = SagaStatus.RUNNING
    assert not await abandon_interrupted(
        store, expected, confirm_fenced=True, confirm_reconciled=True
    )


@pytest.mark.parametrize(
    ("kind", "version"), [(None, "v1"), ("bad", None), ("sequential", ""), ("graph", 1)]
)
async def test_invalid_stored_metadata_fails_closed(kind, version):
    store = InMemorySagaStore()
    await store.create(
        SagaRecord("id", "s", runner_kind=kind, definition_version=version)
    )
    store.claim_pending = AsyncMock()
    r = make("sequential", store, [], "v1")
    with pytest.raises(EventStoreError, match="not pristine"):
        await r.recover_pending("id", **flags())
    store.claim_pending.assert_not_awaited()


async def test_version_and_plan_pinned_before_delayed_claim():
    entered, release = asyncio.Event(), asyncio.Event()

    class Delayed(InMemorySagaStore):
        async def claim_pending(self, record):
            entered.set()
            await release.wait()
            return await super().claim_pending(record)

    store = Delayed()
    await store.create(
        SagaRecord("id", "s", runner_kind="sequential", definition_version="v1")
    )
    calls = []
    r = make("sequential", store, calls, "v1")
    recovery = asyncio.create_task(r.recover_pending("id", **flags()))
    await asyncio.wait_for(entered.wait(), 1)

    class Other(SagaBase):
        name = "s"

    r.register(Other, version="v2")
    release.set()
    await recovery
    assert calls == ["seq"]
    assert (await store.load("id")).definition_version == "v1"
    await r.close()


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [{"name": "runner_kind"}],
        [
            {"name": "runner_kind"},
            {"name": "definition_version"},
            {"name": "runner_kind"},
        ],
        [{"name": 1}],
    ],
)
async def test_sql_initialize_refuses_missing_or_malformed_schema(rows):
    from unittest.mock import MagicMock

    from quadkit.contracts.data.sql.database import QueryResult
    from quadkit.events.sagas.sql import SqlSagaStore

    db = MagicMock()
    db.database_type = "sqlite"
    db.execute = AsyncMock(
        return_value=QueryResult(rows=[], row_count=0, execution_time=0, success=True)
    )
    db.execute_query = AsyncMock(
        return_value=QueryResult(
            rows=rows, row_count=len(rows), execution_time=0, success=True
        )
    )
    with pytest.raises(EventStoreError, match="provenance migration"):
        await SqlSagaStore(db).initialize()


async def test_sql_initialize_redacts_schema_lookup_error():
    from unittest.mock import MagicMock

    from quadkit.contracts.data.sql.database import QueryResult
    from quadkit.events.sagas.sql import SqlSagaStore

    db = MagicMock()
    db.database_type = "postgresql"
    db.execute = AsyncMock(
        return_value=QueryResult(rows=[], row_count=0, execution_time=0, success=True)
    )
    db.execute_query = AsyncMock(side_effect=OSError("private"))
    with pytest.raises(EventStoreError, match="Could not verify saga schema") as exc:
        await SqlSagaStore(db).initialize()
    assert "private" not in str(exc.value)


@pytest.mark.parametrize("kind", ["sequential", "graph"])
async def test_start_pins_version_and_plan_before_create(kind):
    entered, release = asyncio.Event(), asyncio.Event()

    class Delayed(InMemorySagaStore):
        async def create(self, record):
            entered.set()
            await release.wait()
            return await super().create(record)

    store = Delayed()
    calls = []
    r = make(kind, store, calls, "v1")
    start = asyncio.create_task(r.start("s"))
    await asyncio.wait_for(entered.wait(), 1)
    if kind == "sequential":

        class Other(SagaBase):
            name = "s"

        r.register(Other, version="v2")
    else:

        class OtherAction:
            async def execute(self, ctx):
                calls.append("other")
                return SagaStepResult.Ok()

            async def compensate(self, ctx):
                return SagaStepResult.Ok()

        r.define("s", [OrchestratedStep("other", OtherAction())], version="v2")
    release.set()
    saga_id = await start
    await r.close()
    assert calls == ["seq" if kind == "sequential" else "graph"]
    assert (await store.load(saga_id)).definition_version == "v1"


async def test_graph_recovery_pins_version_and_plan_before_claim():
    entered, release = asyncio.Event(), asyncio.Event()

    class Delayed(InMemorySagaStore):
        async def claim_pending(self, record):
            entered.set()
            await release.wait()
            return await super().claim_pending(record)

    class OtherAction:
        async def execute(self, ctx):
            pytest.fail("replacement plan ran")

        async def compensate(self, ctx):
            return SagaStepResult.Ok()

    store = Delayed()
    await store.create(
        SagaRecord("id", "s", runner_kind="graph", definition_version="v1")
    )
    calls = []
    r = make("graph", store, calls, "v1")
    recovery = asyncio.create_task(r.recover_pending("id", **flags()))
    await asyncio.wait_for(entered.wait(), 1)
    r.define("s", [OrchestratedStep("other", OtherAction())], version="v2")
    release.set()
    await recovery
    assert calls == ["graph"]
    assert (await store.load("id")).definition_version == "v1"
    await r.close()
