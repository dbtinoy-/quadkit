"""Pipeline plans and dependency readiness are per execution."""

import asyncio

import pytest

from quadkit import serialization as json
from quadkit.primitives.pipeline import PipelineContext, StepStatus
from quadkit.result import Err, Ok
from quadkit.workflow.pipeline.executor import Pipeline
from quadkit.workflow.pipeline.steps import FunctionStep, PipelineStep


def step(name, func, deps=None):
    return FunctionStep(name, func, dependencies=deps)


@pytest.mark.asyncio
async def test_failure_blocks_transitive_dependents_but_independent_runs():
    calls = []

    async def fail(ctx):
        calls.append("failure")
        return Err(ValueError("private"))

    async def run(ctx):
        calls.append("run")
        return Ok(1)

    pipeline = Pipeline(
        "p",
        [
            step("child", run, ["root"]),
            step("leaf", run, ["child"]),
            step("root", fail),
            step("independent", run),
        ],
    )
    context = PipelineContext("p")
    result = await pipeline.execute(context, fail_fast=False)
    assert result.is_err()
    assert calls == ["failure", "run"]
    results = {
        item.step_name: item.status for item in context.get_metadata("step_results")
    }
    assert results == {
        "root": StepStatus.FAILED,
        "independent": StepStatus.COMPLETED,
        "child": StepStatus.FAILED,
        "leaf": StepStatus.FAILED,
    }


@pytest.mark.asyncio
async def test_skipped_prerequisite_does_not_satisfy_dependents():
    calls = []

    async def run(ctx):
        calls.append(1)
        return Ok(1)

    first = step("first", run)
    first.skip_condition = lambda _ctx: True
    pipeline = Pipeline("p", [first, step("second", run, ["first"])])
    context = PipelineContext("p")
    assert (await pipeline.execute(context)).is_err()
    assert calls == []
    assert [r.status for r in context.get_metadata("step_results")] == [
        StepStatus.SKIPPED,
        StepStatus.FAILED,
    ]


@pytest.mark.asyncio
async def test_recovered_failure_satisfies_dependency():
    calls = []

    async def fail(ctx):
        return Err(ValueError("private"))

    async def recover(ctx, error):
        return Ok("fallback")

    async def dependent(ctx):
        calls.append(ctx.get_step_result("first"))
        return Ok(1)

    first = step("first", fail)
    first.error_handler = recover
    pipeline = Pipeline("p", [first, step("second", dependent, ["first"])])
    assert (await pipeline.execute()).is_ok()
    assert calls == ["fallback"]


@pytest.mark.asyncio
async def test_skip_hook_exception_blocks_child_not_independent():
    calls = []

    class SkipFailure(PipelineStep):
        async def should_skip(self, context):
            raise ValueError("private")

        async def execute(self, context):
            raise AssertionError("must not run")

    async def run(ctx):
        calls.append(1)
        return Ok(1)

    pipeline = Pipeline(
        "p", [SkipFailure("bad"), step("child", run, ["bad"]), step("other", run)]
    )
    context = PipelineContext("p")
    result = await pipeline.execute(context, fail_fast=False)
    assert result.is_err()
    assert calls == [1]
    assert "private" not in str(result.unwrap_err())


@pytest.mark.asyncio
async def test_legacy_checkpoint_is_rejected_before_any_step():
    class Store:
        async def get(self, key):
            return Ok(json.dumps_str({"child": "stale secret"}))

    calls = []

    async def run(ctx):
        calls.append(1)
        return Ok(1)

    pipeline = Pipeline("p", [step("root", run), step("child", run, ["root"])], Store())
    context = PipelineContext("p")
    assert (
        await pipeline.execute(context, checkpoint_id="op", checkpoint_version="v1")
    ).is_err()
    assert "child" not in context.step_results
    assert calls == []


@pytest.mark.asyncio
async def test_plan_snapshotted_before_checkpoint_await():
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    class Store:
        async def get(self, key):
            entered.set()
            await release.wait()
            return Ok(None)

        async def set(self, *args, **kwargs):
            return Ok(None)

        async def delete(self, key):
            return Ok(True)

    async def first(ctx):
        calls.append("first")
        return Ok(1)

    async def second(ctx):
        calls.append("second")
        return Ok(2)

    root, child = step("root", first), step("child", second, ["root"])
    pipeline = Pipeline("p", [child, root], Store())
    task = asyncio.create_task(
        pipeline.execute(checkpoint_id="op", checkpoint_version="v1")
    )
    await asyncio.wait_for(entered.wait(), 2)
    child.name = "renamed"
    child.dependencies[:] = ["missing"]
    pipeline.steps.clear()
    release.set()
    context = (await task).unwrap()
    assert calls == ["first", "second"]
    assert context.get_step_result("child") == 2
    assert "renamed" not in context.step_results


@pytest.mark.asyncio
async def test_mutated_graph_fails_before_checkpoint_read():
    called = []

    class Store:
        async def get(self, key):
            called.append(1)
            return Ok(None)

    async def run(ctx):
        called.append(2)
        return Ok(1)

    a = step("a", run)
    pipeline = Pipeline("p", [a], Store())
    a.dependencies.append("missing")
    result = await pipeline.execute()
    assert result.is_err()
    assert called == []


def test_add_failure_rolls_back_and_long_graph_does_not_recurse():
    async def run(ctx):
        return Ok(1)

    chain = [step(str(i), run, [str(i - 1)] if i else None) for i in range(1500)]
    pipeline = Pipeline("p", chain.copy())
    with pytest.raises(ValueError, match="Duplicate"):
        pipeline.add_step(step("0", run))
    assert len(pipeline.steps) == 1500
    assert len(pipeline._get_execution_order()) == 1500


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [None, Ok(1), Ok("true")])
async def test_invalid_skip_result_blocks_dependents_and_runs_independent(bad):
    calls = []

    class InvalidSkip(PipelineStep):
        async def should_skip(self, context):
            return bad

        async def execute(self, context):
            raise AssertionError("must not execute")

    async def run(ctx):
        calls.append(1)
        return Ok(1)

    context = PipelineContext("p")
    pipeline = Pipeline(
        "p", [InvalidSkip("bad"), step("child", run, ["bad"]), step("other", run)]
    )
    assert (await pipeline.execute(context, fail_fast=False)).is_err()
    assert calls == [1]
    assert len(context.failed_steps) == 2


def test_add_invalid_unknown_dependency_does_not_corrupt_existing_steps():
    async def run(ctx):
        return Ok(1)

    root = step("root", run)
    pipeline = Pipeline("p", [root])
    with pytest.raises(ValueError, match="unknown"):
        pipeline.add_step(step("child", run, ["missing"]))
    assert pipeline.steps == [root]
