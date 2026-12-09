"""Tracker snapshots are independent at every publication boundary."""

import asyncio

import pytest

from quadkit.tasks.progress.tracker import InMemoryProgressTracker


@pytest.mark.asyncio
async def test_metadata_copies_input_get_and_subscribers():
    """Each observer receives independent nested metadata."""
    tracker = InMemoryProgressTracker()
    subscribers = [tracker.subscribe("t"), tracker.subscribe("t")]
    pending = [asyncio.create_task(anext(sub)) for sub in subscribers]
    await asyncio.sleep(0)
    metadata = {"nested": {"items": [1]}}
    await tracker.complete("t", metadata=metadata)
    metadata["nested"]["items"].append(2)
    first, second = await asyncio.gather(*pending)
    first.metadata["nested"]["items"].append(3)
    assert second.metadata == {"nested": {"items": [1]}}
    got = await tracker.get("t")
    assert got.metadata == {"nested": {"items": [1]}}
    got.metadata["nested"]["items"].append(4)
    assert (await tracker.get("t")).metadata == {"nested": {"items": [1]}}
    for sub in subscribers:
        await sub.aclose()


@pytest.mark.asyncio
async def test_late_terminal_subscriber_cannot_mutate_tracker():
    """Late subscribers cannot mutate the stored state."""
    tracker = InMemoryProgressTracker()
    await tracker.complete("t", metadata={"nested": [1]})
    sub = tracker.subscribe("t")
    snap = await anext(sub)
    snap.metadata["nested"].append(2)
    assert (await tracker.get("t")).metadata == {"nested": [1]}
    await sub.aclose()


@pytest.mark.asyncio
async def test_copy_failure_does_not_change_stored_snapshot():
    """Copy errors do not publish partial state."""

    class Uncopyable:
        def __deepcopy__(self, memo):
            raise ValueError("cannot copy")

    tracker = InMemoryProgressTracker()
    await tracker.update("t", 1, 3)
    with pytest.raises(ValueError, match="cannot copy"):
        await tracker.complete("t", metadata={"bad": Uncopyable()})
    assert (await tracker.get("t")).current == 1
