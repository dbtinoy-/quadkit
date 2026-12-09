"""Task ownership and cancellation for explicit parallel strategies."""

import asyncio

import pytest

from quadkit.concurrency.executors.parallel import Parallel
from quadkit.contracts.core import ExecutionStrategy as Strategy


@pytest.mark.asyncio
async def test_race_futures_tie_and_observes_other_exception():
    loop = asyncio.get_running_loop()
    first, second = loop.create_future(), loop.create_future()
    first.set_result(7)
    second.set_exception(ValueError("loser"))
    assert await Parallel.execute(first, second, strategy=Strategy.RACE) == 7
    assert not second._log_traceback


@pytest.mark.asyncio
async def test_empty_race_and_foreign_future_validation():
    with pytest.raises(ValueError, match="at least one"):
        await Parallel.execute(strategy=Strategy.RACE)
    loop = asyncio.new_event_loop()
    try:
        foreign = loop.create_future()
        with pytest.raises(ValueError, match="different event loop"):
            await Parallel.execute(foreign, strategy=Strategy.RACE)
        assert not foreign.cancelled()
        foreign.cancel()
    finally:
        loop.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", [Strategy.RACE, Strategy.AS_COMPLETED])
async def test_failure_cancels_and_joins_sibling(strategy):
    started, cleaned = asyncio.Event(), asyncio.Event()

    async def sibling():
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            cleaned.set()

    async def fail():
        await started.wait()
        raise LookupError("failure")

    with pytest.raises(LookupError, match="failure"):
        await Parallel.execute(sibling(), fail(), strategy=strategy)
    assert cleaned.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", [Strategy.RACE, Strategy.AS_COMPLETED])
async def test_parent_repeated_cancel_waits_for_child_cleanup(strategy):
    started, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def child():
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()

    parent = asyncio.create_task(Parallel.execute(child(), strategy=strategy))
    await started.wait()
    parent.cancel()
    await cleaning.wait()
    parent.cancel()
    await asyncio.sleep(0)
    assert not parent.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await parent


@pytest.mark.asyncio
async def test_race_cancels_external_future_and_duplicate_input():
    loop = asyncio.get_running_loop()
    pending, done = loop.create_future(), loop.create_future()
    done.set_result("winner")
    assert (
        await Parallel.execute(pending, pending, done, strategy=Strategy.RACE)
        == "winner"
    )
    assert pending.cancelled()


@pytest.mark.asyncio
async def test_partial_scheduling_failure_joins_created_future(monkeypatch):
    loop = asyncio.get_running_loop()
    pending, second = loop.create_future(), loop.create_future()
    original = asyncio.ensure_future
    calls = 0

    def create(value):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("schedule failed")
        return original(value)

    monkeypatch.setattr(asyncio, "ensure_future", create)
    with pytest.raises(RuntimeError, match="schedule failed"):
        await Parallel.execute(pending, second, strategy=Strategy.RACE)
    assert pending.cancelled()
    assert not second.done()
    second.cancel()


@pytest.mark.asyncio
async def test_race_accepts_custom_awaitable():
    class Custom:
        def __await__(self):
            async def value():
                return 42

            return value().__await__()

    assert await Parallel.execute(Custom(), strategy=Strategy.RACE) == 42


@pytest.mark.asyncio
async def test_gather_failure_still_allows_siblings_to_continue():
    started, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def sibling():
        started.set()
        await release.wait()
        finished.set()

    async def fail():
        await started.wait()
        raise LookupError

    with pytest.raises(LookupError):
        await Parallel.execute(sibling(), fail(), strategy=Strategy.GATHER)
    release.set()
    await asyncio.wait_for(finished.wait(), 1)
