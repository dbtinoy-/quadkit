"""Memory result store capacity and listing semantics."""

from typing import Any

import pytest

from quadkit.tasks.models.job import JobResult
from quadkit.tasks.results.core import InMemoryResultStore


@pytest.mark.parametrize("capacity", [0, -1, True, 1.5])
def test_invalid_capacity_is_rejected(capacity: Any) -> None:
    """Zero, negative, boolean and non-integral limits cannot be used."""
    with pytest.raises(ValueError, match="positive integer"):
        InMemoryResultStore(max_size=capacity)


async def test_nonpositive_result_limits_are_empty() -> None:
    """Result listing treats all nonpositive limits consistently."""
    store = InMemoryResultStore()
    await store.store("a", JobResult.ok(1))
    await store.store("b", JobResult.fail("failed"))
    for limit in (0, -1):
        assert await store.get_completed(limit) == []
        assert await store.get_failed(limit) == []
