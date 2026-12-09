"""Cache progress records reject corrupt numeric and metadata shapes."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.contracts.infra.tasks import TaskQueueError
from quadkit.result import Ok
from quadkit.tasks.progress.cache_backend import CacheBackendProgressStore
from quadkit.tasks.progress.core import ProgressInfo


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("current", True),
        ("total", "5"),
        ("percentage", float("nan")),
        ("started_at", float("inf")),
        ("updated_at", "1"),
        ("estimated_remaining_seconds", False),
        ("metadata", []),
        ("message", 1),
    ],
)
async def test_corruption_fails_reads_and_writes_before_cache_mutation(field, value):
    """Reject malformed progress fields before returning or saving data."""
    cache = MagicMock()
    payload = {"job_id": "id", field: value}
    cache.get = AsyncMock(return_value=Ok(payload))
    cache.set = AsyncMock(return_value=Ok(None))
    store = CacheBackendProgressStore(cache)
    with pytest.raises(TaskQueueError, match="Invalid task progress data"):
        await store.get("id")
    info = ProgressInfo(job_id="id")
    setattr(info, field, value)
    with pytest.raises(TaskQueueError, match="Invalid task progress data"):
        await store.save(info)
    cache.set.assert_not_awaited()


@pytest.mark.asyncio
async def test_valid_values_with_unknown_progress_and_missing_optional_fields():
    """Continue accepting missing optional fields with their defaults."""
    cache = MagicMock()
    cache.get = AsyncMock(return_value=Ok('{"job_id":"id"}'))
    store = CacheBackendProgressStore(cache)
    info = await store.get("id")
    assert info is not None
    assert info.current == 0
    assert info.metadata == {}
    assert info.estimated_remaining_seconds is None
