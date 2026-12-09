"""Opt-in atomic JSON projection over an isolated MongoDB retained feed."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from quadkit.events.messages.event import Event
from quadkit.events.stores.mongodb.retained_feed import MongoRetainedFeed
from quadkit.events.stores.redis_projection import (
    RedisProjectionSnapshot,
    RedisProjectionStep,
    RedisRetainedProjection,
)

__all__ = ["MongoProjectionSnapshot", "MongoProjectionStep", "MongoRetainedProjection"]


@dataclass(frozen=True)
class MongoProjectionSnapshot(RedisProjectionSnapshot):
    """Detached MongoDB projection state and committed position."""


@dataclass(frozen=True)
class MongoProjectionStep(RedisProjectionStep):
    """One MongoDB projection advance result."""

    snapshot: MongoProjectionSnapshot


class MongoRetainedProjection(RedisRetainedProjection):
    """Pure reducer projection: one MongoDB document holds state and cursor.

    This is not ProjectionManager, a distributed effect fence, or a multi-key
    transaction. See the guide for durability and operator requirements.
    """

    _feed_type = MongoRetainedFeed
    _backend_name = "MongoDB"
    _document_format = "quadkit.retained-mongodb-projection.v1"
    _key_suffix = "mongodb-retained-projection-v1"

    def __init__(
        self,
        feed: MongoRetainedFeed,
        store: Any,
        namespace: str,
        projection_id: UUID,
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
            feed,
            store,
            namespace,
            projection_id,
            max_state_bytes=max_state_bytes,
            max_attempts=max_attempts,
        )

    @staticmethod
    def _mongo_snapshot(snapshot: RedisProjectionSnapshot) -> MongoProjectionSnapshot:
        return MongoProjectionSnapshot(
            snapshot.feed_id, snapshot.projection_id, snapshot.position, snapshot.state
        )

    async def snapshot(self) -> MongoProjectionSnapshot:
        """Read detached MongoDB state and validate its feed position."""
        return self._mongo_snapshot(await super().snapshot())

    async def advance(
        self, reducer: Callable[[Any, Event], Any]
    ) -> MongoProjectionStep:
        """Apply at most one event to state and position with a single CAS."""
        step = await super().advance(reducer)
        return MongoProjectionStep(self._mongo_snapshot(step.snapshot), step.processed)
