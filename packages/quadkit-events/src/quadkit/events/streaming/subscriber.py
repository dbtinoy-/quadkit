"""Event subscriber for consuming event streams.

The subscriber connects to event stores and processes events.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
import inspect
from typing import TYPE_CHECKING, Any, cast
from uuid import UUID, uuid4

if TYPE_CHECKING:
    from collections.abc import Callable

    from quadkit.events.messages.event import Event
    from quadkit.events.stores.base import EventStoreProtocol

from quadkit.events.exceptions import EventStoreError
from quadkit.logging import get_logger

logger = get_logger(__name__)


def _checkpoint_name(name: str, group_id: str | None, partition: int | None) -> str:
    if group_id:
        if partition is not None:
            return f"sub:{group_id}:{name}:{partition}"
        return f"sub:{group_id}:{name}"
    return name


def _checkpoint_position(value: Any) -> int:
    if type(value) is not int or value < 0:
        raise EventStoreError("Checkpoint store returned an invalid position")
    return value


class SubscriptionState(StrEnum):
    """State of a subscription."""

    ACTIVE = "active"
    PAUSED = "paused"
    STOPPED = "stopped"
    ERROR = "error"


@dataclass
class Subscription:
    """Represents an event subscription."""

    id: UUID = field(default_factory=uuid4)
    name: str = ""
    group_id: str | None = None  # MF-03: Group ID for competing consumers
    partition: int | None = None
    total_partitions: int | None = None
    event_types: set[type[Event]] = field(default_factory=set)
    handler: Callable | None = None
    state: SubscriptionState = SubscriptionState.ACTIVE
    position: int = 0
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    last_event_at: datetime | None = None
    events_processed: int = 0
    errors: int = 0


class EventSubscriber:
    """Subscribes to and consumes event streams.

    Supports:
    - Multiple subscriptions
    - Position tracking (checkpoints / CheckpointStore)
    - Automatic retry
    - Catch-up subscriptions
    - Competing Consumer Groups (MF-03)
    """

    def __init__(
        self,
        event_store: EventStoreProtocol | None = None,
        checkpoint_store: Any | None = None,
        checkpoint_interval: int = 100,
        total_partitions: int = 4,  # Default partitions for groups
        *,
        allow_unsafe_sequence_cursors: bool = False,
    ):
        """Initialize the subscriber.

        The opt-in permits known non-commit-ordered cursors, which can lose
        events even without a persisted checkpoint. It does not make them safe.
        """
        if type(checkpoint_interval) is not int or checkpoint_interval <= 0:
            raise ValueError("checkpoint_interval must be a positive integer")
        if type(allow_unsafe_sequence_cursors) is not bool:
            raise ValueError("allow_unsafe_sequence_cursors must be a boolean")
        self._allow_unsafe_sequence_cursors = allow_unsafe_sequence_cursors
        self._event_store = event_store
        self._checkpoint_store = checkpoint_store
        self._checkpoint_interval = checkpoint_interval
        self._total_partitions = total_partitions
        self._subscriptions: dict[UUID, Subscription] = {}
        self._running = False
        self._tasks: dict[UUID, asyncio.Task[None]] = {}
        self._direct_iterators: dict[UUID, object] = {}
        self._cancelling: set[asyncio.Task[None]] = set()
        self._lifecycle_loop: asyncio.AbstractEventLoop | None = None

    def _check_lifecycle_loop(self) -> None:
        loop = asyncio.get_running_loop()
        if self._lifecycle_loop is None:
            self._lifecycle_loop = loop
        elif self._lifecycle_loop is not loop:
            raise EventStoreError("Subscriber lifecycle is bound to one event loop")

    async def _run_consumer(self, subscription: Subscription) -> None:
        # Ensure the task is tracked before invoking user code, even with an
        # eager task factory that starts coroutines inside create_task().
        await asyncio.sleep(0)
        await self._consume(subscription)

    def _spawn(self, subscription: Subscription) -> asyncio.Task[None]:
        coro = self._run_consumer(subscription)
        try:
            task = asyncio.create_task(coro)
        except BaseException:  # noqa: BLE001 — the coroutine never started; closing it keeps asyncio from warning
            coro.close()
            raise
        self._tasks[subscription.id] = task

        def finished(done: asyncio.Task[None]) -> None:
            self._cancelling.discard(done)
            if self._tasks.get(subscription.id) is done:
                del self._tasks[subscription.id]
            if not done.cancelled():
                error = done.exception()
                if error is not None:
                    logger.error(
                        "Subscriber task failed", error_type=type(error).__name__
                    )

        task.add_done_callback(finished)
        return task

    def _cancel_task(self, task: asyncio.Task[None]) -> None:
        if not task.done() and task not in self._cancelling:
            self._cancelling.add(task)
            task.cancel()

    @staticmethod
    async def _join_tasks(tasks: list[asyncio.Task[None]]) -> None:
        if tasks:
            # Cancelling a waiter must not re-cancel a consumer's cleanup.
            await asyncio.shield(asyncio.gather(*tasks, return_exceptions=True))

    async def _save_checkpoint(self, name: str, position: int) -> None:
        store = self._checkpoint_store
        if store is None:
            raise EventStoreError("Checkpoint store is unavailable")
        result = await store.save_checkpoint(name, position)
        if result is not None:
            raise EventStoreError("Invalid checkpoint save acknowledgement")

    async def _release_checkpoint_lease(self, name: str, owner: str) -> None:
        store = self._checkpoint_store
        if store is None:
            raise EventStoreError("Checkpoint store is unavailable")
        result = await store.release_lock(name, owner)
        if result is not None:
            raise EventStoreError("Invalid checkpoint lease release acknowledgement")

    def _require_supported_cursor(self) -> None:
        """Reject stores known to expose allocation-ordered, not commit-ordered cursors."""
        if (
            self._event_store is not None
            and getattr(self._event_store, "sequence_cursor_commit_ordered", None)
            is False
            and not self._allow_unsafe_sequence_cursors
        ):
            raise EventStoreError(
                "Event store sequence cursor can skip late commits; "
                "set allow_unsafe_sequence_cursors=True only if event loss is acceptable"
            )

    async def subscribe(
        self,
        name: str,
        handler: Callable[[Event], Any],
        event_types: set[type[Event]] | None = None,
        from_position: int = 0,
        group_id: str | None = None,
        partition: int | None = None,
    ) -> Subscription:
        """Create a subscription."""
        self._check_lifecycle_loop()
        self._require_supported_cursor()
        if type(from_position) is not int or from_position < 0:
            raise ValueError("from_position must be a non-negative integer")
        position = from_position
        if group_id and self._checkpoint_store:
            checkpoint = _checkpoint_position(
                await self._checkpoint_store.get_checkpoint(
                    _checkpoint_name(name, group_id, partition)
                )
            )
            position = checkpoint or from_position

        subscription = Subscription(
            name=name,
            group_id=group_id,
            partition=partition,
            total_partitions=(
                self._total_partitions if group_id and partition is not None else None
            ),
            event_types=event_types or set(),
            handler=handler,
            position=position,
        )

        self._subscriptions[subscription.id] = subscription
        return subscription

    async def unsubscribe(self, subscription_id: UUID) -> bool:
        """Remove a subscription.

        Args:
            subscription_id: Subscription ID

        Returns:
            True if subscription was removed
        """
        self._check_lifecycle_loop()
        subscription = self._subscriptions.get(subscription_id)
        if subscription is None:
            return False
        if subscription_id in self._direct_iterators:
            raise EventStoreError("Close the direct event iterator first")
        task = self._tasks.get(subscription_id)
        if task is asyncio.current_task():
            raise EventStoreError("A subscriber task cannot unsubscribe itself")
        subscription.state = SubscriptionState.STOPPED
        if task is not None:
            self._cancel_task(task)
            await self._join_tasks([task])
        if self._subscriptions.get(subscription_id) is subscription:
            del self._subscriptions[subscription_id]
            return True
        return False

    def get_subscription(self, subscription_id: UUID) -> Subscription | None:
        """Get a subscription by ID."""
        return self._subscriptions.get(subscription_id)

    def get_subscriptions(self) -> list[Subscription]:
        """Get all subscriptions."""
        return list(self._subscriptions.values())

    async def start(self) -> None:
        """Start missing active consumers; do not overlap unfinished cleanup."""
        self._check_lifecycle_loop()
        self._require_supported_cursor()
        if not self._running and any(not task.done() for task in self._tasks.values()):
            raise EventStoreError("Subscriber is still stopping")
        for sub_id, subscription in self._subscriptions.items():
            if (
                subscription.state is SubscriptionState.ACTIVE
                and sub_id in self._direct_iterators
            ):
                raise EventStoreError("Close the direct event iterator first")
            task = self._tasks.get(sub_id)
            if (
                subscription.state is SubscriptionState.ACTIVE
                and task is not None
                and task in self._cancelling
                and not task.done()
            ):
                raise EventStoreError("Subscription is still stopping")
        was_running = self._running
        self._running = True
        created: list[asyncio.Task[None]] = []
        try:
            for sub_id, subscription in self._subscriptions.items():
                task = self._tasks.get(sub_id)
                if subscription.state is SubscriptionState.ACTIVE and (
                    task is None or task.done()
                ):
                    created.append(self._spawn(subscription))
        except BaseException:  # noqa: BLE001 — restores the previous running state and cancels the tasks it created
            self._running = was_running
            for task in created:
                self._cancel_task(task)
            raise

    async def stop(self) -> None:
        """Cancel each consumer once and wait for cleanup without recancelling it."""
        self._check_lifecycle_loop()
        tasks = list(self._tasks.values())
        if asyncio.current_task() in tasks:
            raise EventStoreError("A subscriber task cannot stop itself")
        self._running = False
        for task in tasks:
            self._cancel_task(task)
        await self._join_tasks(tasks)

    async def pause(self, subscription_id: UUID) -> bool:
        """Pause a subscription and wait for its consumer to finish cleanup."""
        self._check_lifecycle_loop()
        subscription = self._subscriptions.get(subscription_id)
        if subscription is None or subscription.state is SubscriptionState.STOPPED:
            return False
        if subscription_id in self._direct_iterators:
            raise EventStoreError("Close the direct event iterator first")
        task = self._tasks.get(subscription_id)
        if task is asyncio.current_task():
            raise EventStoreError("A subscriber task cannot pause itself")
        subscription.state = SubscriptionState.PAUSED
        if task is not None:
            self._cancel_task(task)
            await self._join_tasks([task])
        return True

    async def resume(self, subscription_id: UUID) -> bool:
        """Resume a paused subscription after its previous consumer has exited."""
        self._check_lifecycle_loop()
        subscription = self._subscriptions.get(subscription_id)
        if subscription is None or subscription.state is not SubscriptionState.PAUSED:
            return False
        if subscription_id in self._direct_iterators:
            raise EventStoreError("Close the direct event iterator first")
        self._require_supported_cursor()
        task = self._tasks.get(subscription_id)
        if task is not None and not task.done():
            raise EventStoreError("Subscription is still stopping")
        subscription.state = SubscriptionState.ACTIVE
        try:
            if self._running:
                self._spawn(subscription)
        except BaseException:  # noqa: BLE001 — marks the subscription PAUSED before propagating
            subscription.state = SubscriptionState.PAUSED
            raise
        return True

    def _can_consume(self, subscription: Subscription) -> bool:
        """Read live state anew across asynchronous suspension points."""
        return self._running and subscription.state == SubscriptionState.ACTIVE

    async def _consume(self, subscription: Subscription) -> None:
        """Consume events for a subscription."""
        if not self._event_store:
            return

        owner_id = str(uuid4())
        checkpoint_name = _checkpoint_name(
            subscription.name, subscription.group_id, subscription.partition
        )

        try:
            while self._can_consume(subscription):
                self._require_supported_cursor()
                # MF-03: Acquire lock if using group_id
                locked = True
                if subscription.group_id and self._checkpoint_store:
                    locked = await self._checkpoint_store.acquire_lock(
                        checkpoint_name,
                        owner_id,
                        timeout=30.0,
                    )
                    if type(locked) is not bool:
                        # An invalid acknowledgement may follow acquisition.
                        # Release only this owner's lease; the outcome can still
                        # be unknown if the store or cleanup fails.
                        try:
                            await self._release_checkpoint_lease(
                                checkpoint_name, owner_id
                            )
                        except Exception:  # noqa: BLE001 — best-effort ambiguous-claim cleanup
                            logger.warning(
                                "Could not release ambiguous subscription lease"
                            )
                        raise EventStoreError("Invalid subscription lease result")

                if not locked:
                    await asyncio.sleep(5.0)  # Wait for lease to expire or be released
                    continue

                try:
                    if not self._can_consume(subscription):
                        continue
                    if subscription.group_id and self._checkpoint_store:
                        # Another consumer may have progressed since subscribe()
                        # or since our last scan. Reload only after the lease.
                        checkpoint = _checkpoint_position(
                            await self._checkpoint_store.get_checkpoint(checkpoint_name)
                        )
                        subscription.position = max(subscription.position, checkpoint)
                    if not self._can_consume(subscription):
                        continue
                    processed_any = False
                    last_seen_position = subscription.position
                    async for event in cast("Any", self._event_store).stream_all(
                        from_position=subscription.position,
                        partition=subscription.partition,
                        total_partitions=subscription.total_partitions,
                    ):
                        # Subscription state may change while the
                        # generator is suspended on each yield.
                        if not self._can_consume(subscription):
                            break

                        # An advancing cursor is necessary but not sufficient:
                        # the store must also prevent late-visible rows behind it.
                        position = getattr(event, "sequence_number", None)
                        if type(position) is not int or position <= last_seen_position:
                            raise ValueError(
                                "Event store returned an invalid stream position"
                            )
                        last_seen_position = position

                        # Filter by event type if specified
                        if (
                            subscription.event_types
                            and type(event) not in subscription.event_types
                        ):
                            continue

                        try:
                            if subscription.handler:
                                result = subscription.handler(event)
                                if inspect.isawaitable(result):
                                    await result
                        except Exception as e:  # noqa: BLE001 — stop at this event and retry it on the next pass
                            subscription.errors += 1
                            logger.error(
                                "Error processing subscription %s message",
                                subscription.id,
                                error_type=type(e).__name__,
                            )
                            break

                        # A handler may suppress cancellation or complete while
                        # shutdown is pending. Do not advance past that event.
                        if not self._can_consume(subscription):
                            break
                        subscription.events_processed += 1
                        subscription.last_event_at = datetime.now(UTC)
                        subscription.position = position
                        processed_any = True

                        # Checkpoint failures are not handler failures: stop the
                        # consumer instead of proceeding to later events.
                        if (
                            self._checkpoint_store
                            and subscription.events_processed
                            % self._checkpoint_interval
                            == 0
                        ):
                            await self._save_checkpoint(checkpoint_name, position)

                    # Final checkpoint for this batch
                    if self._checkpoint_store and processed_any:
                        await self._save_checkpoint(
                            checkpoint_name, subscription.position
                        )

                finally:
                    # Release lock if using group_id
                    if subscription.group_id and self._checkpoint_store:
                        await self._release_checkpoint_lease(checkpoint_name, owner_id)

                if self._running:
                    await asyncio.sleep(1.0)  # Small gap before re-acquiring

        except Exception:  # noqa: BLE001 — subscription consumer background task; log and mark ERROR state
            if self._running and subscription.state is SubscriptionState.ACTIVE:
                subscription.state = SubscriptionState.ERROR
            logger.error(
                "Subscription %s stopped after a consumer error", subscription.id
            )

    async def events(self, subscription_id: UUID, batch_size: int = 100) -> Any:
        """Async generator for subscription events.

        Args:
            subscription_id: Subscription ID
            batch_size: Events per batch

        Yields:
            Events from the subscription
        """
        self._check_lifecycle_loop()
        subscription = self._subscriptions.get(subscription_id)
        if not subscription or not self._event_store:
            return
        self._require_supported_cursor()
        if type(batch_size) is not int or batch_size < 1:
            raise ValueError("batch_size must be a positive integer")
        if type(subscription.position) is not int or subscription.position < 0:
            raise EventStoreError("Subscription has an invalid stream position")
        if subscription.state is not SubscriptionState.ACTIVE:
            raise EventStoreError("Subscription is not active")
        task = self._tasks.get(subscription_id)
        if subscription_id in self._direct_iterators or (
            task is not None and not task.done()
        ):
            raise EventStoreError("Subscription already has an active consumer")

        ticket = object()
        self._direct_iterators[subscription_id] = ticket

        def release_slot() -> None:
            if self._direct_iterators.get(subscription_id) is ticket:
                del self._direct_iterators[subscription_id]

        stream = None
        try:
            last_seen = subscription.position
            stream = cast("Any", self._event_store).stream_all(
                from_position=subscription.position,
                batch_size=batch_size,
                partition=subscription.partition,
                total_partitions=subscription.total_partitions,
            )
            async for event in stream:
                position = getattr(event, "sequence_number", None)
                if type(position) is not int or position <= last_seen:
                    raise EventStoreError(
                        "Event store returned an invalid stream position"
                    )
                last_seen = position
                if (
                    subscription.event_types
                    and type(event) not in subscription.event_types
                ):
                    continue
                subscription.position = position
                yield event
        finally:
            cleanup_pending = False
            try:
                close = getattr(stream, "aclose", None)
                if callable(close):
                    result = close()
                    if inspect.isawaitable(result):
                        cleanup = asyncio.ensure_future(result)

                        def finished(done: asyncio.Future[Any]) -> None:
                            release_slot()
                            if not done.cancelled():
                                error = done.exception()
                                if error is not None:
                                    logger.error(
                                        "Direct event iterator cleanup failed",
                                        error_type=type(error).__name__,
                                    )

                        cleanup.add_done_callback(finished)
                        try:
                            await asyncio.shield(cleanup)
                        finally:
                            cleanup_pending = not cleanup.done()
            finally:
                if not cleanup_pending:
                    release_slot()


__all__ = ["EventSubscriber", "Subscription", "SubscriptionState"]
