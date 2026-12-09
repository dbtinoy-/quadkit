"""DLQ deletion must not discard indexes or invent successful counts."""

from unittest.mock import AsyncMock

import pytest

from quadkit.tasks.dlq.backend import InMemoryDLQBackend, StateStoreDLQBackend
from quadkit.tasks.dlq.persistent import PersistentDeadLetterQueue
from quadkit.tasks.models.job import JobProtocol


class _Store:
    def __init__(self):
        self.values = {}
        self.bad_key = None
        self.bad_reply = None

    async def get(self, key):
        return self.values.get(key)

    async def set(self, key, value, ttl=None):
        self.values[key] = value

    async def delete(self, key):
        if key == self.bad_key:
            return self.bad_reply
        return self.values.pop(key, None) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [None, 1, "yes"])
async def test_invalid_delete_does_not_remove_index_or_report_success(bad):
    """Partial deletion keeps the index to enable reconciliation."""
    store = _Store()
    backend = StateStoreDLQBackend(store)
    await backend.add("first", {"job_id": "first"})
    await backend.add("second", {"job_id": "second"})
    store.bad_key = "dlq:second"
    store.bad_reply = bad
    with pytest.raises(RuntimeError, match="outcome unknown"):
        await backend.clear()
    assert "dlq:__index__" in store.values
    assert await backend.get("second") is not None
    assert await backend.get("first") is None


@pytest.mark.asyncio
async def test_clear_counts_only_actually_deleted_records():
    """Already absent records are not counted as deleted."""
    store = _Store()
    backend = StateStoreDLQBackend(store)
    await backend.add("a", {"job_id": "a"})
    await backend.add("b", {"job_id": "b"})
    await store.delete("dlq:a")
    assert await backend.clear() == 1
    assert not store.values


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [None, 1, "yes"])
async def test_public_remove_and_purge_reject_invalid_ack(bad):
    """Bad backend results do not appear successful."""
    backend = InMemoryDLQBackend()
    dlq = PersistentDeadLetterQueue(backend=backend)
    await dlq.add(JobProtocol(id="job", name="work"), "failed")
    backend.remove = AsyncMock(return_value=bad)
    with pytest.raises(RuntimeError, match="outcome unknown"):
        await dlq.remove("job")
    with pytest.raises(RuntimeError, match="outcome unknown"):
        await dlq.purge(older_than_hours=0)
    assert dlq.get_stats()["total_purged"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [None, True, -1, "1"])
async def test_public_clear_rejects_malformed_count(bad):
    """A clear operation requires a valid count."""
    backend = InMemoryDLQBackend()
    backend.clear = AsyncMock(return_value=bad)
    with pytest.raises(RuntimeError, match="outcome unknown"):
        await PersistentDeadLetterQueue(backend=backend).clear()
