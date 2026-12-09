"""Checkpoint identity, validation, and failure boundaries."""

import asyncio

import pytest

from quadkit import serialization as json
from quadkit.primitives.pipeline import PipelineContext
from quadkit.result import Err, Ok
from quadkit.workflow.pipeline.checkpoints import prepare_checkpoint
from quadkit.workflow.pipeline.executor import Pipeline
from quadkit.workflow.pipeline.steps import FunctionStep


class Store:
    def __init__(self):
        self.data = {}
        self.fail = None

    async def get(self, key):
        if self.fail == "get":
            raise RuntimeError("secret")
        return Ok(self.data.get(key))

    async def set(self, key, value):
        if self.fail == "set":
            return Err(ValueError("secret"))
        self.data[key] = value
        return Ok(None)

    async def delete(self, key):
        if self.fail == "delete":
            return Ok(None)
        return Ok(self.data.pop(key, None) is not None)


def pipeline(store, calls, fail=True):
    async def a(ctx):
        calls.append("a")
        return Ok({"result": 1})

    async def b(ctx):
        calls.append("b")
        return Err(ValueError("fail")) if fail else Ok(2)

    return Pipeline("p", [FunctionStep("a", a), FunctionStep("b", b, ["a"])], store)


ARGS = {"checkpoint_id": "op", "checkpoint_version": "v1"}


@pytest.mark.asyncio
async def test_identity_and_context_mismatch_do_not_run_steps():
    store, calls = Store(), []
    p = pipeline(store, calls)
    assert (await p.execute(PipelineContext("p", metadata={"x": 1}), **ARGS)).is_err()
    assert calls == ["a", "b"]
    calls.clear()
    for context, args in [
        (PipelineContext("p", metadata={"x": 2}), ARGS),
        (PipelineContext("p", metadata={"x": 1}), {**ARGS, "checkpoint_version": "v2"}),
    ]:
        assert (await p.execute(context, **args)).is_err()
        assert calls == []
    p.steps[1].dependencies.clear()
    assert (await p.execute(PipelineContext("p", metadata={"x": 1}), **ARGS)).is_err()
    assert calls == []


@pytest.mark.asyncio
async def test_malformed_and_dependency_incomplete_records_fail_closed():
    store, calls = Store(), []
    p = pipeline(store, calls)
    graph = [{"name": "a", "dependencies": []}, {"name": "b", "dependencies": ["a"]}]
    key, _, identity = prepare_checkpoint(
        "p", PipelineContext("p"), "op", "v1", graph, True
    )
    for raw in [
        "not json",
        json.dumps_str(
            {
                "format": "quadkit-pipeline-v2",
                "identity": identity,
                "completed": {"b": 1},
            }
        ),
        json.dumps_str(
            {
                "format": "quadkit-pipeline-v2",
                "identity": identity,
                "completed": {"unknown": 1},
            }
        ),
    ]:
        store.data[key] = raw
        assert (await p.execute(**ARGS)).is_err()
        assert calls == []


@pytest.mark.asyncio
async def test_invalid_configuration_store_failures_and_non_json_output():
    store, calls = Store(), []
    p = pipeline(store, calls, False)
    for args in [{}, {"checkpoint_id": "", "checkpoint_version": "v1"}]:
        assert (await p.execute(**args)).is_err()
    assert (
        await p.execute(PipelineContext("p", metadata={"x": object()}), **ARGS)
    ).is_err()
    store.fail = "get"
    assert "secret" not in str((await p.execute(**ARGS)).unwrap_err())
    assert calls == []
    store.fail = "set"
    assert (await p.execute(**ARGS)).is_err()
    assert calls == ["a"]
    store.fail = "delete"
    calls.clear()
    assert (await p.execute(**ARGS)).is_err()
    assert calls == ["a", "b"]

    async def bad(ctx):
        return Ok(object())

    assert (
        await Pipeline("p", [FunctionStep("a", bad)], Store()).execute(**ARGS)
    ).is_err()
    assert (await Pipeline("p", [], None).execute(**ARGS)).is_err()


@pytest.mark.asyncio
async def test_same_instance_concurrent_checkpoint_is_rejected():
    entered, release = asyncio.Event(), asyncio.Event()
    store = Store()

    async def action(ctx):
        entered.set()
        await release.wait()
        return Ok(1)

    p = Pipeline("p", [FunctionStep("a", action)], store)
    first = asyncio.create_task(p.execute(**ARGS))
    await asyncio.wait_for(entered.wait(), 2)
    assert (await p.execute(**ARGS)).is_err()
    release.set()
    assert (await first).is_ok()


@pytest.mark.asyncio
async def test_recovered_step_is_checkpointed_and_resumed():
    from quadkit.workflow.pipeline.steps import PipelineStep

    calls = []
    fail = True

    class Recover(PipelineStep):
        async def execute(self, context):
            calls.append("recover")
            return Err(ValueError("expected"))

        async def on_error(self, context, error):
            return Ok("fallback")

    async def next_step(ctx):
        calls.append("next")
        return Err(ValueError("retry")) if fail else Ok(ctx.get_step_result("recover"))

    p = Pipeline(
        "p", [Recover("recover"), FunctionStep("next", next_step, ["recover"])], Store()
    )
    assert (await p.execute(**ARGS)).is_err()
    fail = False
    context = (await p.execute(**ARGS)).unwrap()
    assert calls == ["recover", "next", "next"]
    assert context.get_step_result("next") == "fallback"


@pytest.mark.asyncio
async def test_cancelled_run_releases_instance_admission():
    entered = asyncio.Event()
    calls = []

    async def action(ctx):
        calls.append(1)
        entered.set()
        if len(calls) == 1:
            await asyncio.Event().wait()
        return Ok(1)

    p = Pipeline("p", [FunctionStep("a", action)], Store())
    task = asyncio.create_task(p.execute(**ARGS))
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (await p.execute(**ARGS)).is_ok()
    assert len(calls) == 2
