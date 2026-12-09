"""Task queue backend implementations.

This module provides concrete implementations of task queue backends
for different storage systems (memory, Redis, RabbitMQ, Postgres).

Memory backend is always available. Redis, RabbitMQ, and Postgres require optional
dependencies to be installed.
"""

from __future__ import annotations

from typing import Any

from quadkit.tasks.backends.memory import MemoryTaskQueue
from quadkit.tasks.backends.postgres_lease import (
    PostgresLeaseDelivery,
    PostgresLeaseInspection,
    PostgresLeaseQueue,
    PostgresLeaseReference,
    install_postgres_lease_queue,
)
from quadkit.tasks.backends.redis_lease import (
    RedisLeaseDelivery,
    RedisLeaseInspection,
    RedisLeaseQueue,
)

__all__ = [
    "MemoryTaskQueue",
    "PostgresLeaseDelivery",
    "PostgresLeaseInspection",
    "PostgresLeaseQueue",
    "PostgresLeaseReference",
    "RedisLeaseDelivery",
    "RedisLeaseInspection",
    "RedisLeaseQueue",
    "install_postgres_lease_queue",
]

# Optional Postgres backend

# Optional Postgres backend
try:
    from quadkit.tasks.backends.postgres import PostgresTaskQueue

    __all__.append("PostgresTaskQueue")
except (ImportError, AttributeError):
    PostgresTaskQueue: Any = None

# Optional Redis backend
try:
    from quadkit.tasks.backends.redis import RedisTaskQueue

    __all__.append("RedisTaskQueue")
except (ImportError, AttributeError):
    RedisTaskQueue: Any = None

# Optional RabbitMQ backend
try:
    from quadkit.tasks.backends.rabbitmq import RabbitMQTaskQueue

    __all__.append("RabbitMQTaskQueue")
except (ImportError, AttributeError):
    RabbitMQTaskQueue: Any = None
