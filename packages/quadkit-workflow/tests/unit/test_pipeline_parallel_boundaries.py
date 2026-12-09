"""Parallel task ownership, fail-fast timing and pipeline timeout results."""

import asyncio

import pytest

from quadkit.primitives.pipeline import PipelineContext
from quadkit.result import Err, Ok
from quadkit.workflow.pipeline.executor import Pipeline
from quadkit.workflow.pipeline.steps import FunctionStep, ParallelStep, PipelineStep


class CustomStep(PipelineStep):
    def __init__(self, name, func):
        super().__init__(name)
        self.func = func

    async def execute(self, context):
        return await self.func(context)


@pytest.mark.asyncio
async def test_fail_fast_waits_past_initial_success_then_cancels_sibling():
    first_done, sibling_started, sibling_finished = (asyncio.Event() for _ in range(3))

    async def first(ctx):
        first_done.set()
        return Ok(1)

    async def failure(ctx):
        await first_done.wait()
        await sibling_started.wait()
        await asyncio.sleep(0)
        return Err(RuntimeError("private"))

    async def slow(ctx):
        sibling_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            sibling_finished.set()

    step = ParallelStep(
        "p",
        [
            CustomStep("first", first),
            CustomStep("failure", failure),
            CustomStep("slow", slow),
        ],
    )
    result = await asyncio.wait_for(step.execute(PipelineContext("p")), 2)
    assert result.is_err()
    assert sibling_finished.is_set()
    assert "private" not in str(result.unwrap_err())


@pytest.mark.asyncio
async def test_cancel_parent_during_first_wait_joins_children():
    started, cleanup, release, finished = (asyncio.Event() for _ in range(4))

    async def slow(ctx):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleanup.set()
            await release.wait()
            finished.set()

    step = ParallelStep("p", [CustomStep("slow", slow)])
    task = asyncio.create_task(step.execute(PipelineContext("p")))
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    await asyncio.wait_for(cleanup.wait(), 2)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished.is_set()


@pytest.mark.asyncio
async def test_fail_fast_false_waits_for_independent_sibling():
    entered, release = asyncio.Event(), asyncio.Event()

    async def bad(ctx):
        return Err(ValueError("private"))

    async def slow(ctx):
        entered.set()
        await release.wait()
        return Ok(1)

    step = ParallelStep(
        "p", [CustomStep("bad", bad), CustomStep("slow", slow)], fail_fast=False
    )
    task = asyncio.create_task(step.execute(PipelineContext("p")))
    await asyncio.wait_for(entered.wait(), 2)
    assert not task.done()
    release.set()
    assert (await asyncio.wait_for(task, 2)).is_err()


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [None, True, "invalid"])
async def test_invalid_child_results_fail_closed(invalid):
    async def bad(ctx):
        return invalid

    assert (
        await ParallelStep("p", [CustomStep("bad", bad)]).execute(PipelineContext("p"))
    ).is_err()


@pytest.mark.asyncio
async def test_self_cancelled_child_fails_and_cancels_other_children():
    started, finished = asyncio.Event(), asyncio.Event()

    async def cancelled(ctx):
        await started.wait()
        raise asyncio.CancelledError

    async def slow(ctx):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()

    step = ParallelStep(
        "p", [CustomStep("cancelled", cancelled), CustomStep("slow", slow)]
    )
    assert (await asyncio.wait_for(step.execute(PipelineContext("p")), 2)).is_err()
    assert finished.is_set()


@pytest.mark.asyncio
async def test_timeout_and_failed_result_are_not_nested_as_success():
    async def fail(ctx):
        return Err(ValueError("private"))

    pipeline = Pipeline("p", [FunctionStep("bad", fail, timeout=1)])
    result = await pipeline.execute()
    assert result.is_err()
    assert "private" not in str(result.unwrap_err())


@pytest.mark.asyncio
async def test_parallel_timeout_error_is_not_nested_as_success():
    async def slow(ctx):
        await asyncio.sleep(1)
        return Ok(1)

    pipeline = Pipeline(
        "p", [ParallelStep("parallel", [CustomStep("slow", slow)], timeout=0.01)]
    )
    result = await pipeline.execute()
    assert result.is_err()


@pytest.mark.asyncio
async def test_success_values_keep_declared_order():
    async def first(ctx):
        await asyncio.sleep(0.01)
        return Ok("first")

    async def second(ctx):
        return Ok("second")

    step = ParallelStep("p", [CustomStep("first", first), CustomStep("second", second)])
    assert (await step.execute(PipelineContext("p"))).unwrap() == ["first", "second"]


@pytest.mark.asyncio
async def test_task_creation_failure_cancels_and_joins_created_tasks(monkeypatch):
    created = []
    original = asyncio.create_task

    def create(coro):
        if created:
            raise RuntimeError("private task error")
        task = original(coro)
        created.append(task)
        return task

    async def slow(ctx):
        await asyncio.Event().wait()

    monkeypatch.setattr(asyncio, "create_task", create)
    step = ParallelStep("p", [CustomStep("a", slow), CustomStep("b", slow)])
    result = await step.execute(PipelineContext("p"))
    assert result.is_err()
    assert "private" not in str(result.unwrap_err())
    assert len(created) == 1
    assert created[0].done()


@pytest.mark.asyncio
async def test_parallel_failure_waits_for_cancelled_sibling_cleanup():
    started, cleanup, release, finished = (asyncio.Event() for _ in range(4))

    async def fail(ctx):
        await started.wait()
        return Err(ValueError("private"))

    async def slow(ctx):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleanup.set()
            await release.wait()
            finished.set()

    step = ParallelStep("p", [CustomStep("failure", fail), CustomStep("slow", slow)])
    task = asyncio.create_task(step.execute(PipelineContext("p")))
    await asyncio.wait_for(cleanup.wait(), 2)
    assert not task.done()
    release.set()
    assert (await asyncio.wait_for(task, 2)).is_err()
    assert finished.is_set()


@pytest.mark.asyncio
async def test_timeout_joins_child_cleanup_before_returning():
    cleanup, release, finished = (asyncio.Event() for _ in range(3))

    async def slow(ctx):
        try:
            await asyncio.Event().wait()
        finally:
            cleanup.set()
            await release.wait()
            finished.set()

    step = ParallelStep("p", [CustomStep("slow", slow)], timeout=0.01)
    task = asyncio.create_task(step.execute(PipelineContext("p")))
    await asyncio.wait_for(cleanup.wait(), 2)
    assert not task.done()
    release.set()
    assert (await asyncio.wait_for(task, 2)).is_err()
    assert finished.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_fast", [True, False])
async def test_repeated_parent_cancellation_joins_child_cleanup(fail_fast):
    started, cleanup, release, finished = (asyncio.Event() for _ in range(4))

    async def slow(ctx):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleanup.set()
            await release.wait()
            finished.set()

    step = ParallelStep("p", [CustomStep("slow", slow)], fail_fast=fail_fast)
    parent = asyncio.create_task(step.execute(PipelineContext("p")))
    await asyncio.wait_for(started.wait(), 2)
    parent.cancel()
    await asyncio.wait_for(cleanup.wait(), 2)
    parent.cancel()
    await asyncio.sleep(0)
    assert not parent.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await parent
    assert finished.is_set()


@pytest.mark.asyncio
async def test_cancellation_during_fail_fast_join_does_not_recancel_child():
    started, cleaning, release, finished = (asyncio.Event() for _ in range(4))

    async def fail(ctx):
        await started.wait()
        return Err(ValueError("failure"))

    async def slow(ctx):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()
            finished.set()

    step = ParallelStep("p", [CustomStep("bad", fail), CustomStep("slow", slow)])
    parent = asyncio.create_task(step.execute(PipelineContext("p")))
    await asyncio.wait_for(cleaning.wait(), 2)
    parent.cancel()
    await asyncio.sleep(0)
    parent.cancel()
    await asyncio.sleep(0)
    assert not parent.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await parent
    assert finished.is_set()
