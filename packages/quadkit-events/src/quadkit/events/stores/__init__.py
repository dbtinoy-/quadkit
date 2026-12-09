"""Event and Snapshot stores for CQRS event sourcing.

This module provides various store implementations:
- InMemoryEventStore: For testing and development
- InMemorySnapshotStore: For testing and development
- SqliteEventStore: Lightweight file-based or in-memory storage (optional)
- PostgresEventStore: Production-grade PostgreSQL store (optional)
- MongoDBEventStore: Production-grade MongoDB store (optional)

Key classes:
- AbstractEventStore: Abstract base for event storage
- AbstractSnapshotStore: Abstract base for snapshot storage
- SnapshotManager: Manages snapshot creation with policies
"""

from __future__ import annotations

import importlib
from typing import Any

from quadkit.events.stores.base import (
    AbstractEventStore,
    AbstractSnapshotStore,
    StoredEvent,
)
from quadkit.events.stores.memory import InMemoryEventStore, InMemorySnapshotStore
from quadkit.events.stores.outbox import (
    AcknowledgedEventSink,
    OutboxEntry,
    OutboxEntryStatus,
    OutboxEventStore,
    OutboxLifecycleError,
    OutboxPublisher,
)
from quadkit.events.stores.snapshot import (
    CompositePolicy,
    EventCountPolicy,
    SnapshotManager,
    SnapshotPolicy,
    TimeBasedPolicy,
)

# Optional imports for database-backed stores
try:
    from quadkit.events.stores.sqlite import (
        SqliteConfig,
        SqliteEventStore,
        SqliteSnapshotStore,
    )

    HAS_SQLITE = True
except ImportError:
    HAS_SQLITE = False

try:
    from quadkit.events.stores.postgres import (
        InstalledPublicationSchema,
        PostgresEventPublication,
        PostgresEventStore,
        PostgresEventStoreConfig,
        PostgresPublishedEventStore,
        PostgresSnapshotStore,
        PublicationAudit,
        install_publication_schema,
    )

    HAS_POSTGRES = True
except ImportError:
    InstalledPublicationSchema: Any = None  # type: ignore[no-redef]  # optional backend fallback
    install_publication_schema: Any = None  # type: ignore[no-redef]  # optional backend fallback
    PostgresEventPublication: Any = None  # type: ignore[no-redef]  # optional backend fallback
    PostgresEventStoreConfig: Any = None  # type: ignore[no-redef]  # optional backend fallback
    PostgresEventStore: Any = None  # type: ignore[no-redef]  # optional backend fallback
    PostgresPublishedEventStore: Any = None  # type: ignore[no-redef]  # optional backend fallback
    PostgresSnapshotStore: Any = None  # type: ignore[no-redef]  # optional backend fallback
    PublicationAudit: Any = None  # type: ignore[no-redef]  # optional backend fallback
    HAS_POSTGRES = False

try:
    from quadkit.events.stores.mongodb import (
        MongoAtomicStringState,
        MongoDBConfig,
        MongoDBEventStore,
        MongoDBSnapshotStore,
        MongoProjectionSnapshot,
        MongoProjectionStep,
        MongoRetainedFeed,
        MongoRetainedPage,
        MongoRetainedProjection,
    )

    HAS_MONGODB = True
except ImportError:
    HAS_MONGODB = False

try:
    from quadkit.events.stores.redis import RedisEventStore
    from quadkit.events.stores.redis_atomic import AtomicRedisEventStore
    from quadkit.events.stores.redis_projection import (
        RedisProjectionSnapshot,
        RedisProjectionStep,
        RedisRetainedProjection,
    )
    from quadkit.events.stores.redis_retained import (
        RedisRetainedFeed,
        RedisRetainedPage,
    )

    HAS_REDIS = True
except ImportError:
    RedisEventStore: Any = None  # type: ignore[no-redef]  # optional backend fallback
    AtomicRedisEventStore: Any = None  # type: ignore[no-redef]  # optional backend fallback
    RedisRetainedFeed: Any = None  # type: ignore[no-redef]  # optional backend fallback
    RedisRetainedPage: Any = None  # type: ignore[no-redef]  # optional backend fallback
    RedisProjectionSnapshot: Any = None  # type: ignore[no-redef]  # optional backend fallback
    RedisProjectionStep: Any = None  # type: ignore[no-redef]  # optional backend fallback
    RedisRetainedProjection: Any = None  # type: ignore[no-redef]  # optional backend fallback
    HAS_REDIS = False


__all__ = [
    "HAS_MONGODB",
    "HAS_POSTGRES",
    "HAS_REDIS",
    "HAS_SQLITE",
    "AbstractEventStore",
    "AbstractSnapshotStore",
    "AcknowledgedEventSink",
    "CompositePolicy",
    "EventCountPolicy",
    "InMemoryEventStore",
    "InMemorySnapshotStore",
    "OutboxEntry",
    "OutboxEntryStatus",
    "OutboxEventStore",
    "OutboxLifecycleError",
    "OutboxPublisher",
    "SnapshotManager",
    "SnapshotPolicy",
    "TimeBasedPolicy",
]

# Conditionally add optional exports
if HAS_SQLITE:
    __all__.extend(["SqliteConfig", "SqliteEventStore", "SqliteSnapshotStore"])

if HAS_POSTGRES:
    __all__.extend(
        [
            "InstalledPublicationSchema",
            "PostgresEventPublication",
            "PostgresEventStore",
            "PostgresEventStoreConfig",
            "PostgresPublishedEventStore",
            "PostgresSnapshotStore",
            "PublicationAudit",
            "install_publication_schema",
        ]
    )

if HAS_MONGODB:
    __all__.extend(
        [
            "MongoAtomicStringState",
            "MongoDBConfig",
            "MongoDBEventStore",
            "MongoDBSnapshotStore",
            "MongoProjectionSnapshot",
            "MongoProjectionStep",
            "MongoRetainedFeed",
            "MongoRetainedPage",
            "MongoRetainedProjection",
        ]
    )

if HAS_REDIS:
    __all__.extend(
        [
            "AtomicRedisEventStore",
            "RedisEventStore",
            "RedisProjectionSnapshot",
            "RedisProjectionStep",
            "RedisRetainedFeed",
            "RedisRetainedPage",
            "RedisRetainedProjection",
        ]
    )

_SQLITE_EXPORTS = frozenset({"SqliteConfig", "SqliteEventStore", "SqliteSnapshotStore"})


def __getattr__(name: str) -> Any:
    """Resolve optional SQLite stores on demand.

    The eager import above can lose a race against a partially initialized
    ``quadkit.events`` package (a swallowed ImportError would otherwise leave
    the names unavailable for the rest of the process). Re-resolving on first
    attribute access keeps the optional export usable in that case.
    """
    if name in _SQLITE_EXPORTS:
        global HAS_SQLITE
        module = importlib.import_module("quadkit.events.stores.sqlite")
        HAS_SQLITE = True
        for export in _SQLITE_EXPORTS:
            if export not in __all__:
                __all__.append(export)
        return getattr(module, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
