"""Progress terminal snapshots must remain stable and broadcasts truthful."""

from __future__ import annotations

import asyncio

import pytest

from quadkit.contracts.infra.tasks.progress import ProgressSnapshot, ProgressStatus
from quadkit.tasks.progress import InMemoryProgressTracker


@pytest.mark.parametrize(
    ("current", "total", "expected"),
    [(-1, 10, 0), (1, -1, 0), (10**500, 1, 100), (1, 4, 25), (0, 0, 0)],
)
def test_percent_is_bounded_and_handles_huge_counts(current, total, expected):
    """Percent is bounded even for invalid or very large direct snapshots."""
    assert (
        ProgressSnapshot("t", current, total, ProgressStatus.RUNNING).percent
        == expected
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("current", "total"), [(-1, 1), (0, -1), (True, 1), (1, False), (1.5, 3)]
)
async def test_invalid_update_never_changes_existing_progress(current, total):
    """Invalid counts fail before local publication."""
    tracker = InMemoryProgressTracker()
    await tracker.update("t", 1, 3)
    before = await tracker.get("t")
    with pytest.raises(ValueError, match="nonnegative integers"):
        await tracker.update("t", current, total)
    assert await tracker.get("t") == before


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["update", "complete", "fail", "get", "subscribe"])
async def test_invalid_task_identity_rejected(method):
    """All tracker operations reject an empty task identity."""
    tracker = InMemoryProgressTracker()
    args = {
        "update": ("", 1, 2),
        "complete": ("",),
        "fail": ("", "error"),
        "get": ("",),
        "subscribe": ("",),
    }
    if method == "subscribe":
        with pytest.raises(ValueError, match="task_id"):
            tracker.subscribe("")
    else:
        with pytest.raises(ValueError, match="task_id"):
            await getattr(tracker, method)(*args[method])


@pytest.mark.asyncio
async def test_terminal_closes_live_subscriber_and_cannot_reopen():
    """Subscribers and subsequent readers see the same terminal state."""
    tracker = InMemoryProgressTracker()
    stream = tracker.subscribe("t")
    first = asyncio.create_task(anext(stream))
    await asyncio.sleep(0)
    await tracker.update("t", 1, 3)
    assert (await first).status == ProgressStatus.RUNNING
    terminal = asyncio.create_task(anext(stream))
    await asyncio.sleep(0)
    await tracker.complete("t", "done")
    assert (await terminal).status == ProgressStatus.COMPLETE
    with pytest.raises(StopAsyncIteration):
        await anext(stream)
    before = await tracker.get("t")
    for operation in (
        tracker.update("t", 2, 3),
        tracker.fail("t", "late"),
        tracker.complete("t", "again"),
    ):
        with pytest.raises(ValueError, match="already terminal"):
            await operation
    assert await tracker.get("t") == before
    assert [item async for item in tracker.subscribe("t")] == [before]


@pytest.mark.asyncio
async def test_concurrent_terminal_race_has_one_winner():
    """Two competing terminal updates cannot both publish."""
    tracker = InMemoryProgressTracker()
    outcomes = await asyncio.gather(
        tracker.complete("t", "ok"), tracker.fail("t", "error"), return_exceptions=True
    )
    assert sum(outcome is None for outcome in outcomes) == 1
    assert sum(isinstance(outcome, ValueError) for outcome in outcomes) == 1
    assert (await tracker.get("t")).status in (
        ProgressStatus.COMPLETE,
        ProgressStatus.FAILED,
    )


@pytest.mark.asyncio
async def test_huge_update_does_not_publish_then_raise():
    """Large integer percentages cannot raise after publication."""
    tracker = InMemoryProgressTracker()
    await tracker.update("t", 10**500, 1)
    assert (await tracker.get("t")).percent == 100


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["complete", "fail"])
async def test_bad_metadata_does_not_publish_terminal(method):
    """Malformed terminal metadata does not close an active task."""
    tracker = InMemoryProgressTracker()
    await tracker.update("task", 1, 2)
    before = await tracker.get("task")
    with pytest.raises(ValueError, match="metadata"):
        await getattr(tracker, method)("task", "message", [1, 2])
    assert await tracker.get("task") == before


@pytest.mark.asyncio
async def test_bad_message_does_not_publish_progress():
    """Non-text updates fail before any state is stored."""
    tracker = InMemoryProgressTracker()
    with pytest.raises(TypeError, match="message"):
        await tracker.update("task", 1, 2, None)
    assert await tracker.get("task") is None
