"""Progress updates must not leak aliases or leave partial local mutations."""

import pytest

from quadkit.tasks.progress.core import InMemoryProgressStore, ProgressTracker


@pytest.mark.asyncio
async def test_failed_copy_does_not_partially_update():
    """Reject uncopyable metadata before publishing a new local state."""

    class BadCopy:
        def __deepcopy__(self, memo):
            raise ValueError("copy failed")

    tracker = ProgressTracker("job", InMemoryProgressStore())
    await tracker.update(1, 4, "old")
    before = tracker.info
    with pytest.raises(ValueError, match="copy failed"):
        await tracker.update(2, 4, "new", bad=BadCopy())
    assert tracker.info == before


@pytest.mark.asyncio
async def test_save_receives_detached_snapshot_and_estimate_is_reset():
    """Stores cannot mutate tracker state and estimates match current progress."""

    class AliasingStore(InMemoryProgressStore):
        async def save(self, info):
            self._store[info.job_id] = info

    store = AliasingStore()
    tracker = ProgressTracker("job", store)
    tracker._info.started_at -= 10
    await tracker.update(1, 2)
    assert tracker.info.estimated_remaining_seconds is not None
    stored = store._store["job"]
    stored.current = 100
    assert tracker.info.current == 1
    await tracker.update(0, 2)
    assert tracker.info.estimated_remaining_seconds is None
    await tracker.update(3, 2)
    assert tracker.info.estimated_remaining_seconds == 0
    await tracker.fail("error")
    store._store["job"].message = "changed"
    assert tracker.info.message == "FAILED: error"
