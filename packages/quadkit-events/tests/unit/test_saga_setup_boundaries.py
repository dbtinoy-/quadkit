"""Sequential saga plans must be valid before running any action."""

import asyncio
from unittest.mock import MagicMock

import pytest

from quadkit.contracts.workflow.steps import SagaStep
from quadkit.events.sagas.base import SagaBase, saga_step
from quadkit.events.sagas.context import SagaStepResult
from quadkit.events.sagas.manager import SagaManagerProtocol
from quadkit.events.sagas.types import SagaStatus


async def run_saga(cls):
    manager = SagaManagerProtocol()
    manager.register(cls)
    identity = await manager.start(cls.name)
    await asyncio.gather(*manager._background_tasks)
    return await manager.get(identity)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "defect", ["duplicate_action", "duplicate_compensation", "orphan", "empty", "none"]
)
async def test_invalid_decorated_plan_fails_before_any_action(defect):
    calls = []

    async def one(self, ctx):
        calls.append("ran")
        return SagaStepResult.Ok()

    attrs = {"name": "test", "a": saga_step("good")(one)}
    if defect == "duplicate_action":
        attrs["b"] = saga_step("good")(lambda *_args: None)
    elif defect == "duplicate_compensation":
        attrs["b"] = saga_step("good", compensation=True)(lambda *_args: None)
        attrs["c"] = saga_step("good", compensation=True)(lambda *_args: None)
    elif defect == "orphan":
        attrs["b"] = saga_step("missing", compensation=True)(lambda *_args: None)
    else:
        attrs["b"] = saga_step(" " if defect == "empty" else None)(lambda *_args: None)

    record = await run_saga(type("TestSaga", (SagaBase,), attrs))
    assert record.status is SagaStatus.FAILED
    assert record.error == "Saga setup failed"
    assert record.completed_at is not None
    assert calls == []
    assert record.steps == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("retries", [-1, True, 1.2, "1", None])
async def test_invalid_retries_fail_whole_plan_before_first_action(retries):
    calls = []

    class Saga(SagaBase):
        name = "test"

        @saga_step("one")
        async def a(self, ctx):
            calls.append(1)
            return SagaStepResult.Ok()

        @saga_step("two", max_retries=retries)
        async def b(self, ctx):
            return SagaStepResult.Ok()

    record = await run_saga(Saga)
    assert record.status is SagaStatus.FAILED
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("delay", [-1, True, float("nan"), float("inf"), "1", 10**500])
async def test_invalid_delay_fails_before_action(delay):
    calls = []

    class Saga(SagaBase):
        name = "test"

        @saga_step("one", retry_delay=delay)
        async def a(self, ctx):
            calls.append(1)
            return SagaStepResult.Ok()

    record = await run_saga(Saga)
    assert record.status is SagaStatus.FAILED
    assert calls == []


@pytest.mark.asyncio
async def test_invalid_custom_steps_and_factory_exceptions_are_redacted(monkeypatch):
    logger = MagicMock()
    monkeypatch.setattr("quadkit.events.sagas.manager.logger", logger)
    calls = []

    async def action(ctx):
        calls.append(1)
        return SagaStepResult.Ok()

    class Duplicate(SagaBase):
        name = "duplicate"

        def _get_steps(self):
            return [SagaStep("one", action), SagaStep("one", action)]

    class BadFactory(SagaBase):
        name = "factory"

        def __init__(self):
            raise RuntimeError("private factory credential")

    for cls in (Duplicate, BadFactory):
        record = await run_saga(cls)
        assert record.status is SagaStatus.FAILED
        assert record.error == "Saga setup failed"
    assert calls == []
    assert "private" not in str(logger.mock_calls)


@pytest.mark.asyncio
async def test_valid_setup_runs_in_order():
    calls = []

    class Saga(SagaBase):
        name = "test"

        @saga_step("a", max_retries=0, retry_delay=0)
        async def a(self, ctx):
            calls.append("a")
            return SagaStepResult.Ok()

        @saga_step("b")
        async def b(self, ctx):
            calls.append("b")
            return SagaStepResult.Ok()

    record = await run_saga(Saga)
    assert record.status is SagaStatus.COMPLETED
    assert calls == ["a", "b"]


@pytest.mark.asyncio
@pytest.mark.parametrize("defect", ["not_step", "action", "compensation", "blank_name"])
async def test_custom_plan_shapes_are_checked_before_work(defect):
    calls = []

    async def action(ctx):
        calls.append(1)
        return SagaStepResult.Ok()

    class Saga(SagaBase):
        name = "test"

        def _get_steps(self):
            bad = {
                "not_step": object(),
                "action": SagaStep("bad", None),
                "compensation": SagaStep("bad", action, compensation=True),
                "blank_name": SagaStep(" ", action),
            }[defect]
            return [SagaStep("valid", action), bad]

    record = await run_saga(Saga)
    assert record.status is SagaStatus.FAILED
    assert calls == []


@pytest.mark.asyncio
async def test_missing_factory_marks_record_failed():
    from quadkit.events.sagas.types import SagaRecord

    manager = SagaManagerProtocol()
    await manager._store.save(SagaRecord("id", "removed"))
    await manager._run("id")
    record = await manager.get("id")
    assert record.status is SagaStatus.FAILED
    assert record.error == "Saga setup failed"
