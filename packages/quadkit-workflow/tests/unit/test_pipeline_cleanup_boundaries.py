"""Attempted pipeline steps clean up on every exit path."""

import asyncio
from unittest.mock import MagicMock

import pytest

from quadkit import serialization as json
from quadkit.primitives.pipeline import PipelineContext
from quadkit.result import Err, Ok
from quadkit.workflow.pipeline.checkpoints import prepare_checkpoint
from quadkit.workflow.pipeline.executor import Pipeline
from quadkit.workflow.pipeline.steps import FunctionStep, PipelineStep


class TestStep(PipelineStep):
    __test__ = False

    def __init__(self, name, action, cleanup, dependencies=None, timeout=None):
        super().__init__(name, dependencies, timeout=timeout)
        self.action = action
        self.do_cleanup = cleanup

    async def execute(self, context):
        return await self.action(context)

    async def cleanup(self, context):
        return await self.do_cleanup(context)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode", ["returned_error", "raised_error", "timeout", "success", "recovered"]
)
async def test_cleanup_for_attempted_steps(mode):
    calls = []

    async def action(ctx):
        calls.append("execute")
        if mode in {"returned_error", "recovered"}:
            return Err(RuntimeError("private action"))
        if mode == "raised_error":
            raise ValueError("private action")
        if mode == "timeout":
            await asyncio.Event().wait()
        return Ok(42)

    async def cleanup(ctx):
        calls.append("cleanup")
        return Ok(None)

    step = TestStep(
        "first", action, cleanup, timeout=0.01 if mode == "timeout" else None
    )
    if mode == "recovered":

        async def recover(ctx, error):
            return Ok("fallback")

        step.on_error = recover
    result = await Pipeline("p", [step]).execute()
    assert calls == ["execute", "cleanup"]
    assert result.is_ok() == (mode in ("success", "recovered"))
    if result.is_err():
        assert "private" not in str(result.unwrap_err())


@pytest.mark.asyncio
async def test_cleanup_precedes_independent_step_on_continue():
    calls = []

    async def fail(ctx):
        calls.append("fail")
        return Err(ValueError("private"))

    async def cleanup(ctx):
        calls.append("cleanup")
        return Ok(None)

    async def other(ctx):
        calls.append("other")
        return Ok(1)

    pipeline = Pipeline(
        "p", [TestStep("bad", fail, cleanup), FunctionStep("other", other)]
    )
    assert (await pipeline.execute(fail_fast=False)).is_err()
    assert calls == ["fail", "cleanup", "other"]


@pytest.mark.asyncio
async def test_caller_cancellation_waits_for_cleanup():
    started, cleanup_started, release, finished = (asyncio.Event() for _ in range(4))

    async def action(ctx):
        started.set()
        await asyncio.Event().wait()

    async def cleanup(ctx):
        cleanup_started.set()
        await release.wait()
        finished.set()
        return Ok(None)

    pipeline = Pipeline("p", [TestStep("first", action, cleanup)])
    task = asyncio.create_task(pipeline.execute())
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    await asyncio.wait_for(cleanup_started.wait(), 2)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup_kind", ["raise", "err"])
@pytest.mark.parametrize("failed_action", [True, False])
async def test_cleanup_failure_is_redacted_and_does_not_override_result(
    monkeypatch, cleanup_kind, failed_action
):
    logger = MagicMock()
    monkeypatch.setattr("quadkit.workflow.pipeline.executor._logger", lambda: logger)

    async def action(ctx):
        return Err(ValueError("private action")) if failed_action else Ok(1)

    async def cleanup(ctx):
        if cleanup_kind == "raise":
            raise OSError("private cleanup")
        return Err(OSError("private cleanup"))

    result = await Pipeline("p", [TestStep("first", action, cleanup)]).execute()
    assert result.is_err() == failed_action
    assert "private" not in str(logger.mock_calls)
    if failed_action:
        assert "private" not in str(result.unwrap_err())


@pytest.mark.asyncio
async def test_not_attempted_steps_do_not_run_cleanup():
    calls = []

    async def action(ctx):
        calls.append("action")
        return Ok(1)

    async def cleanup(ctx):
        calls.append("cleanup")
        return Ok(None)

    class Skipped(TestStep):
        async def should_skip(self, context):
            return Ok(True)

    graph = [
        {"name": "skipped", "dependencies": []},
        {"name": "resumed", "dependencies": []},
    ]
    key, legacy, identity = prepare_checkpoint(
        "p", PipelineContext("p"), "op", "v1", graph, True
    )
    checkpoint = json.dumps_str(
        {
            "format": "quadkit-pipeline-v2",
            "identity": identity,
            "completed": {"resumed": 42},
        }
    )

    class Store:
        async def get(self, stored_key):
            return Ok(checkpoint if stored_key == key else None)

        async def delete(self, stored_key):
            return Ok(stored_key == key)

    assert legacy != key
    pipeline = Pipeline(
        "p",
        [Skipped("skipped", action, cleanup), TestStep("resumed", action, cleanup)],
        Store(),
    )
    assert (await pipeline.execute(checkpoint_id="op", checkpoint_version="v1")).is_ok()
    assert calls == []


@pytest.mark.asyncio
async def test_cleanup_cancellation_propagates():
    started = asyncio.Event()

    async def action(ctx):
        return Ok(1)

    async def cleanup(ctx):
        started.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(
        Pipeline("p", [TestStep("first", action, cleanup)]).execute()
    )
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_cancellation_during_error_handler_still_runs_cleanup():
    entered = asyncio.Event()
    calls = []

    async def action(ctx):
        return Err(ValueError("failure"))

    async def cleanup(ctx):
        calls.append("cleanup")
        return Ok(None)

    async def on_error(ctx, error):
        entered.set()
        await asyncio.Event().wait()

    step = TestStep("first", action, cleanup)
    step.on_error = on_error
    task = asyncio.create_task(Pipeline("p", [step]).execute())
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert calls == ["cleanup"]


@pytest.mark.asyncio
async def test_cleanup_exception_does_not_mask_cancellation(monkeypatch):
    logger = MagicMock()
    monkeypatch.setattr("quadkit.workflow.pipeline.executor._logger", lambda: logger)
    entered = asyncio.Event()

    async def action(ctx):
        entered.set()
        await asyncio.Event().wait()

    async def cleanup(ctx):
        raise ValueError("private cleanup")

    task = asyncio.create_task(
        Pipeline("p", [TestStep("first", action, cleanup)]).execute()
    )
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert "private" not in str(logger.mock_calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("raises", [True, False])
async def test_cleanup_logging_failure_does_not_override_success(monkeypatch, raises):
    logger = MagicMock()
    logger.warning.side_effect = RuntimeError("private logger")
    monkeypatch.setattr("quadkit.workflow.pipeline.executor._logger", lambda: logger)

    async def action(ctx):
        return Ok(1)

    async def cleanup(ctx):
        if raises:
            raise ValueError("private cleanup")
        return Err(ValueError("private cleanup"))

    assert (await Pipeline("p", [TestStep("first", action, cleanup)]).execute()).is_ok()
    logger.warning.assert_called_once()
