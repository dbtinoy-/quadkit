"""Opt-in MongoDB append-only, single-document event feed."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from quadkit.events.exceptions import EventStoreError
from quadkit.events.stores.redis_retained import RedisRetainedFeed, RedisRetainedPage

__all__ = ["MongoRetainedFeed", "MongoRetainedPage"]


@dataclass(frozen=True)
class MongoRetainedPage(RedisRetainedPage):
    """MongoDB feed page from one validated snapshot."""


class MongoRetainedFeed(RedisRetainedFeed):
    """Bounded feed using MongoAtomicStringState or an equivalent CAS store.

    Separate MongoDB-specific key and format; the generic cursor guard remains.
    Never mix with legacy MongoDB events or the Redis retained feed.
    """

    _document_format = "quadkit.retained-mongodb-events.v1"
    _backend_name = "MongoDB"
    sequence_cursor_commit_ordered = False

    def __init__(
        self,
        store: Any,
        namespace: str,
        feed_id: UUID,
        *,
        max_state_bytes: int = 4_194_304,
        max_attempts: int = 64,
    ) -> None:
        if (
            type(max_state_bytes) is not int
            or not 1 <= max_state_bytes <= 15 * 1024 * 1024
        ):
            raise ValueError("max_state_bytes must be between 1 and 15728640")
        super().__init__(
            store,
            namespace,
            feed_id,
            max_state_bytes=max_state_bytes,
            max_attempts=max_attempts,
        )
        self._key = f"{namespace}:mongodb-retained-events-v1"

    async def _write(self, previous: str | None, document: dict[str, Any]) -> bool:
        try:
            return await super()._write(previous, document)
        except EventStoreError as exc:
            if "exceeds size limit" in str(exc):
                raise EventStoreError(
                    "MongoDB retained feed exceeds size limit"
                ) from None
            raise EventStoreError(
                "MongoDB retained feed write failed; outcome unknown"
            ) from None

    async def read_page(
        self, after_position: int = 0, limit: int = 100
    ) -> MongoRetainedPage:
        page = await super().read_page(after_position, limit)
        return MongoRetainedPage(
            page.feed_id, page.after_position, page.highwater, page.events
        )
