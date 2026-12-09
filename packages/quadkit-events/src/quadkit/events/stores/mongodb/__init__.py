"""
MongoDB event store implementation.

This module provides a MongoDB-based event store using motor
for async database access.
"""

from __future__ import annotations

from quadkit.events.stores.mongodb.atomic_state import MongoAtomicStringState
from quadkit.events.stores.mongodb.config import MongoDBConfig
from quadkit.events.stores.mongodb.event_store import MongoDBEventStore
from quadkit.events.stores.mongodb.retained_feed import (
    MongoRetainedFeed,
    MongoRetainedPage,
)
from quadkit.events.stores.mongodb.retained_projection import (
    MongoProjectionSnapshot,
    MongoProjectionStep,
    MongoRetainedProjection,
)
from quadkit.events.stores.mongodb.snapshot_store import MongoDBSnapshotStore
from quadkit.events.stores.mongodb.utils import deserialize_event, serialize_event

__all__ = [
    "MongoAtomicStringState",
    "MongoDBConfig",
    "MongoDBEventStore",
    "MongoDBSnapshotStore",
    "MongoProjectionSnapshot",
    "MongoProjectionStep",
    "MongoRetainedFeed",
    "MongoRetainedPage",
    "MongoRetainedProjection",
    "deserialize_event",
    "serialize_event",
]
