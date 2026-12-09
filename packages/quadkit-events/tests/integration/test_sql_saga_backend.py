"""Real database saga durability and duplicate admission contracts."""

import asyncio
from datetime import UTC, datetime
import os
from uuid import uuid4

import pytest

from quadkit.events.exceptions import EventStoreError
from quadkit.events.sagas.base import SagaBase, saga_step
from quadkit.events.sagas.context import SagaStepResult
from quadkit.events.sagas.manager import SagaManagerProtocol
from quadkit.events.sagas.orchestrator import OrchestratedStep, SagaOrchestrator
from quadkit.events.sagas.sql import SqlSagaStore
from quadkit.events.sagas.types import SagaRecord, SagaStatus, SagaStepRecord
from quadkit.sql.providers.sqlite_provider import SQLiteProvider


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
async def test_saga_store_durability_and_atomic_create(backend, tmp_path):
    if backend == "postgres":
        url = os.environ.get("QUADKIT_TEST_POSTGRES_URL")
        if not url:
            pytest.skip("PostgreSQL required")
        from quadkit.sql.providers.postgres_provider import PostgresProvider

        first, second = PostgresProvider(url), PostgresProvider(url)
    else:
        first = SQLiteProvider(str(tmp_path / "sagas.db"))
        second = SQLiteProvider(str(tmp_path / "sagas.db"))
    await first.connect()
    await second.connect()
    try:
        if backend == "postgres":
            schema = f"saga_test_{uuid4().hex}"
            await first.execute(f'CREATE SCHEMA "{schema}"')
            await first.execute(f'SET search_path TO "{schema}"')
            await second.execute(f'SET search_path TO "{schema}"')
        a, b = SqlSagaStore(first), SqlSagaStore(second)
        await a.initialize()
        one = SagaRecord("id", "order", data={"who": "one"})
        two = SagaRecord("id", "order", data={"who": "two"})
        results = await asyncio.gather(a.create(one), b.create(two))
        assert sorted(results) == [False, True]
        saved = await b.load("id")
        assert saved.data == {"who": "one" if results[0] else "two"}
        saved.status = SagaStatus.COMPLETED
        saved.steps["step"] = SagaStepRecord("step", output={"value": 3})
        saved.completed_at = datetime(2025, 1, 1, tzinfo=UTC)
        await b.save(saved)
        observed = await a.load("id")
        assert observed.status == SagaStatus.COMPLETED
        assert observed.steps["step"].output == {"value": 3}
        assert observed.completed_at == datetime(2025, 1, 1)
        assert len(await a.list_by_name("order")) == 1
        assert await a.delete("id") is True
        assert await b.delete("id") is False
        assert await b.load("id") is None

        calls = []

        class Saga(SagaBase):
            name = "order"

            @saga_step("step")
            async def execute(self, ctx):
                calls.append(ctx.saga_id)
                return SagaStepResult.Ok()

        managers = [SagaManagerProtocol(a), SagaManagerProtocol(b)]
        for manager in managers:
            manager.register(Saga)
        started = await asyncio.gather(
            *(manager.start("order", saga_id="manager-id") for manager in managers),
            return_exceptions=True,
        )
        assert sum(item == "manager-id" for item in started) == 1
        assert sum(isinstance(item, EventStoreError) for item in started) == 1
        await asyncio.gather(
            *(task for manager in managers for task in manager._background_tasks)
        )
        assert calls == ["manager-id"]
        assert (await b.load("manager-id")).status is SagaStatus.COMPLETED

        compensated = []

        class Leaf:
            def __init__(self, name, fail=False):
                self.name = name
                self.fail = fail

            async def execute(self, ctx):
                return (
                    SagaStepResult.fail("business failure")
                    if self.fail
                    else SagaStepResult.Ok({self.name: 1})
                )

            async def compensate(self, ctx):
                compensated.append(self.name)
                return SagaStepResult.Ok()

        orchestrator = SagaOrchestrator(a)
        orchestrator.define(
            "orchestrated",
            [
                OrchestratedStep(
                    "group",
                    Leaf("unused"),
                    parallel=[
                        OrchestratedStep("ok", Leaf("ok")),
                        OrchestratedStep("bad", Leaf("bad", fail=True)),
                    ],
                )
            ],
        )
        orchestrated_id = await orchestrator.start("orchestrated")
        await asyncio.gather(*orchestrator._background_tasks)
        persisted = await b.load(orchestrated_id)
        assert persisted.status is SagaStatus.COMPENSATED
        assert persisted.steps["ok"].status.value == "compensated"
        assert persisted.steps["bad"].error == "business failure"
        assert persisted.steps["group"].error == "Parallel saga step failed"
        assert compensated == ["ok"]
        persisted.data["lossy"] = (1, 2)
        with pytest.raises(EventStoreError, match="Could not encode"):
            await a.save(persisted)
        assert "lossy" not in (await b.load(orchestrated_id)).data
        await first.execute(
            a._sql("UPDATE saga_records SET data = ? WHERE saga_id = ?"),
            ['{"private":1,"private":2}', orchestrated_id],
        )
        with pytest.raises(
            EventStoreError, match="Invalid saga database record"
        ) as exc:
            await b.load(orchestrated_id)
        assert "private" not in str(exc.value)
    finally:
        if backend == "postgres" and "a" in locals():
            await first.execute("DROP TABLE IF EXISTS saga_records")
        await second.disconnect()
        await first.disconnect()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_sqlite_saga_rejects_lossy_writes_and_corrupt_json(tmp_path):
    """A refused payload cannot replace a valid row; corrupt rows fail closed."""
    first = SQLiteProvider(str(tmp_path / "saga_json.db"))
    await first.connect()
    try:
        store = SqlSagaStore(first)
        await store.initialize()
        record = SagaRecord("id", "s", data={"items": [1]})
        assert await store.create(record)
        record.data["items"] = (1, 2)
        with pytest.raises(EventStoreError, match="Could not encode"):
            await store.save(record)
        assert (await store.load("id")).data == {"items": [1]}
        raw = '{"private":1,"private":2}'
        await first.execute(
            "UPDATE saga_records SET data = ? WHERE saga_id = ?", [raw, "id"]
        )
        with pytest.raises(
            EventStoreError, match="Invalid saga database record"
        ) as exc:
            await store.load("id")
        assert "private" not in str(exc.value)
    finally:
        await first.disconnect()
