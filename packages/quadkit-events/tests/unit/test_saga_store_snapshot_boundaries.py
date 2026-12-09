"""Memory saga state must change only on a successful save."""

import asyncio
from copy import deepcopy

import pytest

from quadkit.events.sagas.base import SagaBase, saga_step
from quadkit.events.sagas.context import SagaStepResult
from quadkit.events.sagas.manager import SagaManagerProtocol
from quadkit.events.sagas.orchestrator import OrchestratedStep, SagaOrchestrator
from quadkit.events.sagas.store import InMemorySagaStore
from quadkit.events.sagas.types import SagaRecord, SagaStatus, SagaStepRecord


@pytest.mark.asyncio
async def test_store_snapshots_inputs_loads_and_lists():
    store = InMemorySagaStore()
    record = SagaRecord(
        "id",
        "saga",
        data={"nested": [1]},
        steps={"one": SagaStepRecord("one", output={"data": [2]})},
    )
    await store.save(record)
    saved_time = record.updated_at
    record.data["nested"].append(3)
    record.steps["one"].output["data"].append(4)
    loaded = await store.load("id")
    assert loaded.updated_at == saved_time
    assert loaded.data == {"nested": [1]}
    assert loaded.steps["one"].output == {"data": [2]}
    loaded.data["nested"].append(5)
    listed = await store.list_by_name("saga")
    listed[0].steps["one"].output["data"].append(6)
    assert (await store.load("id")).data == {"nested": [1]}
    assert (await store.load("id")).steps["one"].output == {"data": [2]}
    await store.save(loaded)
    assert (await store.load("id")).data == {"nested": [1, 5]}


@pytest.mark.asyncio
async def test_failed_copy_preserves_existing_state_and_input_timestamp():
    class NoCopy:
        def __deepcopy__(self, memo):
            raise ValueError("no copy")

    store = InMemorySagaStore()
    record = SagaRecord("id", "saga", data={"value": [1]})
    await store.save(record)
    prior = deepcopy(record)
    record.data["value"] = NoCopy()
    old_time = record.updated_at
    with pytest.raises(ValueError, match="no copy"):
        await store.save(record)
    assert record.updated_at == old_time
    assert await store.load("id") == prior


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["manager", "orchestrator"])
async def test_running_steps_do_not_leak_unsaved_data(kind):
    started, release = asyncio.Event(), asyncio.Event()
    store = InMemorySagaStore()

    async def execute(ctx):
        ctx.data["items"].append("working")
        started.set()
        await release.wait()
        return SagaStepResult.Ok({"result": ["done"]})

    if kind == "manager":

        class TestSaga(SagaBase):
            name = "saga"

            @saga_step("first")
            async def first(self, ctx):
                return await execute(ctx)

        runner = SagaManagerProtocol(store)
        runner.register(TestSaga)
    else:

        class Action:
            async def execute(self, ctx):
                return await execute(ctx)

            async def compensate(self, ctx):
                return SagaStepResult.Ok()

        runner = SagaOrchestrator(store)
        runner.define("saga", [OrchestratedStep(name="first", action=Action())])
    saga_id = await runner.start("saga", {"items": ["initial"]})
    try:
        await asyncio.wait_for(started.wait(), 2)
        running = await store.load(saga_id)
        assert running.status == SagaStatus.RUNNING
        assert running.data == {"items": ["initial"]}
        running.data["items"].append("external")
        assert (await store.load(saga_id)).data == {"items": ["initial"]}
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(*runner._background_tasks), 2)
    final = await store.load(saga_id)
    assert final.status == SagaStatus.COMPLETED
    assert final.steps["first"].output == {"result": ["done"]}
