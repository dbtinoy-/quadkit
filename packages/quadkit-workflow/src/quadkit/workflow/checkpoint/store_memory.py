"""In-memory content-addressed checkpoint store for testing."""

from __future__ import annotations

from collections.abc import Sequence
from copy import deepcopy

from quadkit.contracts.workflow.content_checkpoint import (
    ContentCheckpointEntry,
    ContentCheckpointKey,
)

__all__ = ["InMemoryContentCheckpointStore"]


class InMemoryContentCheckpointStore:
    """In-memory dict-backed checkpoint store for testing."""

    def __init__(self) -> None:
        self._store: dict[str, ContentCheckpointEntry] = {}

    async def get(self, key: ContentCheckpointKey) -> ContentCheckpointEntry | None:
        return deepcopy(self._store.get(key.as_str()))

    async def set(
        self, key: ContentCheckpointKey, entry: ContentCheckpointEntry
    ) -> None:
        self._store[key.as_str()] = deepcopy(entry)

    async def evict(self, key: ContentCheckpointKey) -> None:
        self._store.pop(key.as_str(), None)

    async def list_by_stage(
        self,
        stage_id: str,
        tenant_id: str | None = None,
        limit: int = 100,
    ) -> Sequence[ContentCheckpointKey]:
        if type(limit) is not int or limit < 0:
            raise ValueError("limit must be a non-negative integer")
        prefix = ContentCheckpointKey.listing_prefix(stage_id, tenant_id)
        results: list[ContentCheckpointKey] = []
        for key_str in self._store:
            if key_str.startswith(prefix):
                results.append(ContentCheckpointKey.from_str(key_str))
        return results[:limit]
