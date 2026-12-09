"""Opt-in cooperative pump for a guarded PostgreSQL publication feed."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import math
from typing import TYPE_CHECKING, Any

from quadkit.events.exceptions import EventStoreError
from quadkit.events.stores.postgres.guarded_publication import (
    GuardedPostgresEventPublication,
    GuardedPostgresEventPublisher,
)
from quadkit.events.stores.postgres.publication import _positive
from quadkit.events.stores.postgres.transactional_consumer import (
    FencedPublicationConsumer,
    _name,
    _raise_if_cancelling,
    _ttl,
    _uuid,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from uuid import UUID

__all__ = ["FencedPublicationWorker", "PublicationWorkerReport"]


@dataclass(frozen=True)
class PublicationWorkerReport:
    """Counts observed by a normally stopped worker, not a history audit."""

    published: int
    processed: int
    position: int | None


class FencedPublicationWorker:
    """Run guarded publishing and same-transaction consumption until stopped.

    The worker owns neither connection. Publisher and consumer require separate,
    dedicated connections and the same provisioned feed identity. Only handler
    writes made through the supplied connection in its transaction are coupled
    to the checkpoint; external effects are not fenced. No automatic recovery
    from errors or cancellation is attempted. See the events guide.
    """

    def __init__(
        self,
        publisher: GuardedPostgresEventPublisher | GuardedPostgresEventPublication,
        consumer: FencedPublicationConsumer,
        name: str,
        owner: UUID,
        handler: Callable[[Any, dict[str, Any]], Awaitable[Any]],
        *,
        create_if_missing: bool = False,
        lease_seconds: float = 30.0,
        poll_interval: float = 1.0,
        batch_size: int = 100,
        max_events_per_cycle: int = 100,
    ) -> None:
        if not isinstance(
            publisher, (GuardedPostgresEventPublisher, GuardedPostgresEventPublication)
        ):
            raise TypeError("A guarded PostgreSQL publisher is required")
        if not isinstance(consumer, FencedPublicationConsumer):
            raise TypeError("A fenced PostgreSQL consumer is required")
        guard = publisher._guard
        if guard._connection is consumer._connection:
            raise ValueError("Publisher and consumer require separate connections")
        if any(
            getattr(guard, key) != getattr(consumer, key)
            for key in ("_feed_id", "_events", "_feed", "_counter", "_cp", "_meta")
        ):
            raise ValueError("Publisher and consumer feed identities must match")
        self._name = _name(name)
        self._owner = _uuid(owner, "owner")
        if not callable(handler):
            raise TypeError("handler must be callable")
        if type(create_if_missing) is not bool:
            raise ValueError("create_if_missing must be a boolean")
        self._duration = _ttl(lease_seconds)
        if (
            type(poll_interval) not in (int, float)
            or not math.isfinite(poll_interval)
            or not 0.001 <= poll_interval <= self._duration / 3
        ):
            raise ValueError(
                "poll_interval must be at least 0.001 seconds and at most one third of lease_seconds"
            )
        _positive(batch_size, "batch_size")
        _positive(max_events_per_cycle, "max_events_per_cycle")
        if batch_size > 10_000 or max_events_per_cycle > 10_000:
            raise ValueError("worker batch limits must not exceed 10000")
        self._publisher = publisher
        self._consumer = consumer
        self._handler = handler
        self._create = create_if_missing
        self._poll = float(poll_interval)
        self._batch_size = batch_size
        self._max_events = max_events_per_cycle
        self._started = False

    async def run(self, stop: asyncio.Event) -> PublicationWorkerReport:
        """Run once; stop is graceful and does not interrupt in-flight operations.

        Errors/cancellation propagate without releasing the lease or retrying.
        The owner must fence old work, inspect durable state, and reconcile
        uncertain outcomes before starting a new worker. Stop can wait forever
        for a blocked handler or database operation; enforce external timeouts.
        """
        if not isinstance(stop, asyncio.Event):
            raise TypeError("stop must be an asyncio.Event")
        if self._started:
            raise EventStoreError("Publication worker can only be run once")
        self._started = True
        published = processed = 0
        position: int | None = None
        lease = None
        while not stop.is_set():
            _raise_if_cancelling()
            if lease is None:
                if self._create:
                    lease = await self._consumer.claim(
                        self._name, self._owner, self._duration
                    )
                else:
                    lease = await self._consumer.claim_existing(
                        self._name, self._owner, self._duration
                    )
                _raise_if_cancelling()
                if lease is None:
                    await self._wait(stop)
                    continue
                position = lease.position
            if stop.is_set():
                break
            lease = await self._consumer.renew(lease, self._duration)
            _raise_if_cancelling()
            if lease.position != position:
                raise EventStoreError("Publication worker checkpoint changed")
            count = await self._publisher.publish_batch(self._batch_size)
            _raise_if_cancelling()
            if type(count) is not int or not 0 <= count <= self._batch_size:
                raise EventStoreError(
                    "Invalid publication worker batch acknowledgement"
                )
            published += count
            processed_this_cycle = 0
            for _ in range(self._max_events):
                if stop.is_set():
                    break
                lease = await self._consumer.renew(lease, self._duration)
                _raise_if_cancelling()
                if lease.position != position:
                    raise EventStoreError("Publication worker checkpoint changed")
                assert position is not None
                next_position = await self._consumer.process_next(
                    lease, position, self._handler
                )
                _raise_if_cancelling()
                if next_position is None:
                    break
                if type(next_position) is not int or next_position != position + 1:
                    raise EventStoreError(
                        "Invalid publication worker checkpoint acknowledgement"
                    )
                position = next_position
                processed += 1
                processed_this_cycle += 1
            # Drain bounded batches without sleeping while there is clearly
            # more work. Partial batches poll rather than spin.
            if not stop.is_set() and (
                count < self._batch_size and processed_this_cycle < self._max_events
            ):
                await self._wait(stop)
        _raise_if_cancelling()
        if lease is not None:
            await self._consumer.release(lease)
            _raise_if_cancelling()
        return PublicationWorkerReport(published, processed, position)

    async def _wait(self, stop: asyncio.Event) -> None:
        try:
            await asyncio.wait_for(stop.wait(), timeout=self._poll)
        except TimeoutError:
            pass
        _raise_if_cancelling()
