"""Initial execution must match the identity and input accepted at admission."""

# ruff: noqa: D103

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from quadkit.events.exceptions import EventStoreError
from quadkit.events.sagas import (
    SagaBase,
    SagaManagerProtocol,
    SagaRecord,
    SagaStepResult,
    saga_step,
)
from quadkit.events.sagas.orchestrator import OrchestratedStep, SagaOrchestrator
from quadkit.events.sagas.store import InMemorySagaStore

pytestmark = pytest.mark.asyncio


def runner(kind, store, calls):
    if kind == "sequential":

        class Example(SagaBase):
            name = "s"

            @saga_step("run", max_retries=0)
            async def run(self, ctx):
                calls.append(ctx.data)
                return SagaStepResult.Ok()

        result = SagaManagerProtocol(store)
        result.register(Example)
    else:

        class Action:
            async def execute(self, ctx):
                calls.append(ctx.data)
                return SagaStepResult.Ok()

            async def compensate(self, ctx):
                return SagaStepResult.Ok()

        result = SagaOrchestrator(store)
        result.define("s", [OrchestratedStep("run", Action())])
    return result


@pytest.mark.parametrize("kind", ["sequential", "graph"])
@pytest.mark.parametrize("tamper", ["name", "data", "bool", "created", "id"])
async def test_background_refuses_changed_admission(kind, tamper):
    class Changed(InMemorySagaStore):
        async def create(self, record):
            result = await super().create(record)
            stored = self._records[record.saga_id]
            if tamper == "name":
                stored.saga_name = "other"
            elif tamper == "data":
                stored.data["x"] = 2
            elif tamper == "bool":
                stored.data["x"] = True
            elif tamper == "created":
                stored.created_at += timedelta(seconds=1)
            else:
                stored.saga_id = "other"
            return result

    store = Changed()
    store.claim_pending = AsyncMock(wraps=store.claim_pending)
    calls = []
    r = runner(kind, store, calls)
    await r.start("s", {"x": 1})
    task = next(iter(r._background_tasks))
    with pytest.raises(EventStoreError, match=r"identity|admission"):
        await task
    assert calls == []
    store.claim_pending.assert_not_awaited()
    await r.close()


@pytest.mark.parametrize("kind", ["sequential", "graph"])
@pytest.mark.parametrize(
    "invalid",
    [
        {"value": float("nan")},
        {"value": float("inf")},
        {"value": (1, 2)},
        {1: "invalid"},
        {"value": b"secret"},
        {"value": "\ud800"},
    ],
)
async def test_invalid_data_is_rejected_before_create(kind, invalid):
    store = InMemorySagaStore()
    store.create = AsyncMock(wraps=store.create)
    r = runner(kind, store, [])
    with pytest.raises(ValueError, match="plain JSON object") as exc:
        await r.start("s", invalid)
    assert "secret" not in str(exc.value)
    store.create.assert_not_awaited()
    await r.close()


@pytest.mark.parametrize("kind", ["sequential", "graph"])
async def test_cyclic_data_rejected_without_writes(kind):
    store = InMemorySagaStore()
    store.create = AsyncMock()
    r = runner(kind, store, [])
    value = {}
    value["self"] = value
    with pytest.raises(ValueError, match="plain JSON object"):
        await r.start("s", value)
    store.create.assert_not_awaited()
    await r.close()


@pytest.mark.parametrize("kind", ["sequential", "graph"])
async def test_admission_snapshot_detached_before_store_wait(kind):
    entered, release = asyncio.Event(), asyncio.Event()

    class Slow(InMemorySagaStore):
        async def create(self, record):
            entered.set()
            await release.wait()
            return await super().create(record)

    store = Slow()
    calls = []
    r = runner(kind, store, calls)
    data = {"x": [1]}
    task = asyncio.create_task(r.start("s", data))
    await entered.wait()
    data["x"].append(2)
    release.set()
    saga_id = await task
    await r.close()
    assert calls == [{"x": [1]}]
    assert (await store.load(saga_id)).data == {"x": [1]}


@pytest.mark.parametrize("kind", ["sequential", "graph"])
async def test_loading_snapshot_uses_detached_copy(kind):
    class Shared(InMemorySagaStore):
        async def load(self, saga_id):
            return self._records.get(saga_id)

        async def claim_pending(self, expected):
            result = await super().claim_pending(expected)
            # A store keeps a reference to the loaded object; mutating that object
            # cannot change the execution snapshot already held by the runner.
            if result:
                self.returned.data["x"] = "changed"
            return result

    store = Shared()
    original_load = store.load

    async def load(saga_id):
        store.returned = await original_load(saga_id)
        return store.returned

    store.load = load
    calls = []
    r = runner(kind, store, calls)
    await r.start("s", {"x": 1})
    await r.close()
    assert calls == [{"x": 1}]


async def test_utc_and_naive_creation_time_compare_equally_for_sql_compatibility():
    from quadkit.events.sagas.store import _admission_fingerprint

    now = datetime.now(UTC)
    first = SagaRecord("id", "s", created_at=now)
    second = SagaRecord("id", "s", created_at=now.replace(tzinfo=None))
    assert _admission_fingerprint(first) == _admission_fingerprint(second)


@pytest.mark.parametrize("kind", ["sequential", "graph"])
async def test_falsey_store_is_not_replaced(kind):
    class Falsey(InMemorySagaStore):
        def __bool__(self):
            return False

    store = Falsey()
    calls = []
    r = runner(kind, store, calls)
    saga_id = await r.start("s", {"x": 1})
    await r.close()
    assert (await store.load(saga_id)).data == {"x": 1}
    assert calls == [{"x": 1}]
