"""Sequential saga manager result, compensation and privacy boundaries."""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from quadkit.events.sagas.base import SagaBase, saga_step
from quadkit.events.sagas.context import SagaContext, SagaStepResult
from quadkit.events.sagas.manager import SagaManagerProtocol
from quadkit.events.sagas.store import InMemorySagaStore, _SagaCheckpoint
from quadkit.events.sagas.types import (
    SagaRecord,
    SagaStatus,
    SagaStepRecord,
    SagaStepStatus,
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad", [None, True, {}, SagaStepResult(1), SagaStepResult(True, output=None)]
)
async def test_invalid_step_result_fails_without_retry(bad):
    calls = []

    async def action(ctx):
        calls.append(1)
        return bad

    step = SimpleNamespace(name="a", action=action, max_retries=3, retry_delay=0)
    state = SagaStepRecord("a")
    result = await SagaManagerProtocol()._execute_step(
        step, SagaContext("1", "s"), state
    )
    assert result.success is False
    assert result.error == "Invalid saga step result"
    assert calls == [1]
    assert state.completed_at is not None


@pytest.mark.asyncio
async def test_step_exception_redacted_and_retried(monkeypatch):
    logger = MagicMock()
    monkeypatch.setattr("quadkit.events.sagas.manager.logger", logger)
    attempts = []

    async def action(ctx):
        attempts.append(1)
        raise OSError("private credential")

    step = SimpleNamespace(name="a", action=action, max_retries=2, retry_delay=0)
    state = SagaStepRecord("a")
    result = await SagaManagerProtocol()._execute_step(
        step, SagaContext("1", "s"), state
    )
    assert result.error == "Saga step failed (OSError)"
    assert len(attempts) == state.attempts == 3
    assert state.completed_at is not None
    assert "private" not in str(logger.mock_calls)


@pytest.mark.asyncio
async def test_returned_failure_is_not_retried():
    calls = []

    async def action(ctx):
        calls.append(1)
        return SagaStepResult.fail("explicit error")

    step = SimpleNamespace(name="a", action=action, max_retries=3, retry_delay=0)
    state = SagaStepRecord("a")
    result = await SagaManagerProtocol()._execute_step(
        step, SagaContext("1", "s"), state
    )
    assert result.error == "explicit error"
    assert calls == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome",
    [None, True, SagaStepResult(1), SagaStepResult.fail("x"), "raise", "missing"],
)
async def test_compensation_failure_marks_saga_failed_but_attempts_earlier(outcome):
    calls = []

    async def good(ctx):
        calls.append("good")
        return SagaStepResult.Ok()

    async def bad(ctx):
        calls.append("bad")
        if outcome == "raise":
            raise RuntimeError("private")
        return outcome

    steps = [
        SimpleNamespace(name="good", compensation=good),
        SimpleNamespace(name="bad", compensation=None if outcome == "missing" else bad),
    ]
    store = InMemorySagaStore()
    record = SagaRecord(saga_id="1", saga_name="s", error="original")
    record.steps = {name: SagaStepRecord(name) for name in ("good", "bad")}
    record.status = SagaStatus.RUNNING
    await store.create(record)
    await SagaManagerProtocol(store)._compensate(
        steps, SagaContext("1", "s"), record, _SagaCheckpoint(store, record)
    )
    saved = await store.load("1")
    assert saved.status is SagaStatus.FAILED
    assert saved.steps["bad"].status is SagaStepStatus.FAILED
    assert saved.steps["bad"].error == "Saga compensation failed"
    assert saved.steps["good"].status is SagaStepStatus.COMPENSATED
    assert saved.error == "original"
    assert calls[-1] == "good"


@pytest.mark.asyncio
async def test_full_saga_invalid_result_compensates_prior_step():
    calls = []

    class Saga(SagaBase):
        name = "saga"

        @saga_step("first")
        async def a(self, ctx):
            return SagaStepResult.Ok()

        @saga_step("first", compensation=True)
        async def b(self, ctx):
            calls.append("undo")
            return SagaStepResult.Ok()

        @saga_step("second", max_retries=0)
        async def c(self, ctx):
            return {"success": True}

    manager = SagaManagerProtocol()
    manager.register(Saga)
    saga_id = await manager.start("saga")
    await asyncio.gather(*manager._background_tasks)
    record = await manager.get(saga_id)
    assert record.status is SagaStatus.COMPENSATED
    assert record.steps["first"].status is SagaStepStatus.COMPENSATED
    assert record.steps["second"].status is SagaStepStatus.FAILED
    assert record.error == "Invalid saga step result"
    assert calls == ["undo"]


@pytest.mark.asyncio
async def test_compensation_cancellation_propagates():
    async def cancel(ctx):
        raise asyncio.CancelledError

    store = InMemorySagaStore()
    record = SagaRecord("1", "s")
    record.steps["a"] = SagaStepRecord("a")
    record.status = SagaStatus.RUNNING
    await store.create(record)
    step = SimpleNamespace(name="a", compensation=cancel)
    with pytest.raises(asyncio.CancelledError):
        await SagaManagerProtocol(store)._compensate(
            [step], SagaContext("1", "s"), record, _SagaCheckpoint(store, record)
        )
    saved = await store.load("1")
    assert saved.status is SagaStatus.COMPENSATING
