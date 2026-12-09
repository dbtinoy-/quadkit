"""Background outbox publisher that polls pending events and publishes them."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
import inspect
import math
from typing import TYPE_CHECKING, Any

from quadkit.concurrency.task_utils import create_tracked_task
from quadkit.contracts.data.outbox import OutboxStoreProtocol
from quadkit.logging import get_logger
from quadkit.result import Err, Ok
from quadkit.serialization import loads_str as json_loads

if TYPE_CHECKING:
    from quadkit.contracts.domain.events import DomainEvent

logger = get_logger(__name__)


class OutboxSettlementError(RuntimeError):
    """One or more outbox status writes failed and have an unknown outcome."""


class OutboxPublishOutcomeError(RuntimeError):
    """At least one publication may have happened but was not acknowledged."""


class OutboxBatchError(RuntimeError):
    """An outbox batch is malformed or repeats an ID during a drain."""


class OutboxDrainLimitError(OutboxBatchError):
    """A drain reached its batch limit while more rows may be pending."""


class OutboxLifecycleError(RuntimeError):
    """A poller cannot start while its previous task is still stopping."""


class _UnregisteredEventError(LookupError):
    """The event has no registered decoder or raw publisher."""


class _PublishRejectedError(RuntimeError):
    """The bus returned an explicit rejection."""


class _PublishUncertainError(RuntimeError):
    """The bus raised or returned a nonconforming acknowledgement."""


class OutboxPublisher:
    """Polls outbox store and publishes pending events to the event bus.

    When the service writes the event in the business transaction, this loop
    reads committed rows and hands them to the bus. A row is marked delivered
    after the bus accepts it, not after handlers complete. Decode failures and
    explicit rejections are marked permanently failed. A bus exception or
    malformed acknowledgement leaves the row pending with an unknown outcome.
    Status-write failures may also leave rows pending or already updated. This
    is not an exactly-once or guaranteed at-least-once delivery mechanism.

    How a row becomes an event again:

    * ``event_types`` maps the stored ``event_type`` name to its class and
      the row is rebuilt with ``from_dict`` and passed to ``publish`` —
      the only way to reach :class:`quadkit.events.buses.EventBusImpl`,
      whose subscribers are keyed by class.
    * A bus that offers ``publish_raw(event_type=..., payload=...)`` is
      used as-is for names not in the map.
    * Otherwise the row is marked failed with a reason, instead of a
      ``publish_raw`` ``AttributeError`` on every poll.

    Both bus entry points must return the concrete ``Ok(None)`` to acknowledge
    acceptance. ``Err`` is a rejection; anything else is an unknown outcome.

    Args:
        store: The outbox store to poll.
        event_bus: Event bus to publish events to.
        poll_interval: Finite positive seconds between polling cycles. Defaults to 5.
        batch_size: Positive integer maximum events per cycle. Defaults to 50.
        event_types: Stored type name → event class, for ``publish``.
    """

    def __init__(
        self,
        store: OutboxStoreProtocol,
        event_bus: Any,
        poll_interval: float = 5.0,
        batch_size: int = 50,
        event_types: Mapping[str, type[DomainEvent]] | None = None,
    ) -> None:
        if type(batch_size) is not int or batch_size <= 0:
            raise ValueError("Outbox batch size must be a positive integer")
        if type(poll_interval) not in (int, float):
            raise ValueError("Outbox poll interval must be finite and positive")
        try:
            interval = float(poll_interval)
        except OverflowError:
            raise ValueError(
                "Outbox poll interval must be finite and positive"
            ) from None
        if not math.isfinite(interval) or interval <= 0:
            raise ValueError("Outbox poll interval must be finite and positive")
        self._store = store
        self._event_bus = event_bus
        self._poll_interval = interval
        self._batch_size = batch_size
        self._event_types: dict[str, type[DomainEvent]] = dict(event_types or {})
        self._tasks: set[asyncio.Task[Any]] = set()
        self._poll_task: asyncio.Task[None] | None = None
        self._stopping = False
        self._running = False

    def register(self, *event_types: type[DomainEvent]) -> None:
        """Teach the relay more event classes, keyed by class name."""
        for event_type in event_types:
            self._event_types[event_type.__name__] = event_type

    async def start(self) -> None:
        """Start one poller; repeated calls while running are no-ops.

        Raises OutboxLifecycleError if the previous poller is still stopping.
        Lifecycle calls must run on the same event loop.
        """
        task = self._poll_task
        if task is not None and not task.done():
            if self._stopping:
                raise OutboxLifecycleError("Outbox poller is still stopping")
            return
        self._running = True
        self._stopping = False
        coro = self._poll_loop()
        try:
            self._poll_task = create_tracked_task(
                coro, self._tasks, name="outbox_publisher"
            )
        except BaseException:  # noqa: BLE001 — stops the loop and closes an unstarted coroutine before propagating
            self._running = False
            coro.close()
            raise
        logger.info("outbox_publisher_started", poll_interval=self._poll_interval)

    async def stop(self) -> None:
        """Cancel and await the poller without allowing overlapping restarts.

        Cancelling the caller does not abandon or recancel the poller: later
        stop calls can await its cleanup, and start fails until it has ended.
        Cancellation may happen after publication and has an unknown outcome.
        """
        task = self._poll_task
        if task is None or task.done():
            self._running = False
            self._stopping = False
            self._poll_task = None
            return
        if task is asyncio.current_task():
            raise OutboxLifecycleError("Outbox poller cannot stop itself")
        if not self._stopping:
            self._stopping = True
            self._running = False
            task.cancel()
        try:
            # Gather turns the poller's own cancellation into a result; shield
            # still propagates cancellation of this waiter without recancelling
            # a poller that may be performing asynchronous cleanup.
            await asyncio.shield(asyncio.gather(task, return_exceptions=True))
        finally:
            if task.done() and self._poll_task is task:
                self._poll_task = None
                self._stopping = False

    async def drain(self, *, max_batches: int = 1000) -> int:
        """Relay pending rows up to a bounded number of batches.

        Returns the number of rows seen when an empty page is observed. A
        repeated ID, malformed page, uncertain publication or status write
        raises. At the batch limit, a one-row probe distinguishes an empty store
        from remaining work. This is not a snapshot; new rows may arrive at any
        time. Errors or cancellation can occur after events have been published.
        """
        if type(max_batches) is not int or max_batches <= 0:
            raise ValueError("Outbox drain batch limit must be a positive integer")
        total = 0
        seen_ids: set[str] = set()
        for _ in range(max_batches):
            count = await self._process_batch(seen_ids=seen_ids)
            total += count
            if count == 0:
                return total
        if await self._fetch_page(limit=1):
            raise OutboxDrainLimitError("Outbox drain batch limit reached")
        return total

    async def _poll_loop(self) -> None:
        while self._running:
            try:
                await self._process_batch()
            except asyncio.CancelledError:
                break
            except Exception as exc:  # noqa: BLE001 — exception boundary: log error_type, then map to a typed error
                logger.error("outbox_poll_error", error_type=type(exc).__name__)
            if self._running:
                await asyncio.sleep(self._poll_interval)

    async def _publish(self, row: Mapping[str, Any]) -> None:
        """Publish one stored row, raising on anything short of acceptance."""
        payload = json_loads(row["payload"])
        event_type = self._event_types.get(row["event_type"])
        # Decode before entering the bus boundary: decoding failures are permanent.
        event = event_type.from_dict(payload) if event_type is not None else None
        no_raw_publisher = object()
        try:
            if event_type is not None:
                result = await self._event_bus.publish(event)
            else:
                try:
                    publish_raw = self._event_bus.publish_raw
                except AttributeError:
                    # A descriptor that exists but raises is not evidence that
                    # publication is unavailable or that it had no side effects.
                    if (
                        inspect.getattr_static(
                            self._event_bus, "publish_raw", no_raw_publisher
                        )
                        is not no_raw_publisher
                    ):
                        raise
                    publish_raw = no_raw_publisher
                if publish_raw is no_raw_publisher:
                    result = no_raw_publisher
                else:
                    result = await publish_raw(
                        event_type=row["event_type"], payload=payload
                    )
        except Exception:  # noqa: BLE001 — bus may raise after accepting the event
            raise _PublishUncertainError(
                "Outbox publication has unknown outcome"
            ) from None
        if result is no_raw_publisher:
            raise _UnregisteredEventError("No event class or raw publisher")
        if type(result) is Err:
            raise _PublishRejectedError("Event bus rejected outbox event")
        if type(result) is not Ok or result.unwrap() is not None:
            raise _PublishUncertainError("Outbox publication has unknown outcome")

    async def _fetch_page(self, *, limit: int) -> list[dict[str, Any]]:
        """Validate the whole page before it can trigger publication."""
        page = await self._store.fetch_pending(limit=limit)
        if not isinstance(page, list) or len(page) > limit:
            raise OutboxBatchError("Invalid outbox page")
        rows: list[dict[str, Any]] = []
        ids: set[str] = set()
        for item in page:
            if not isinstance(item, Mapping):
                raise OutboxBatchError("Invalid outbox row")
            row = dict(item)
            event_id = row.get("id")
            if type(event_id) is not str or not event_id or event_id in ids:
                raise OutboxBatchError("Invalid or duplicate outbox ID")
            ids.add(event_id)
            rows.append(row)
        return rows

    async def _process_batch(self, *, seen_ids: set[str] | None = None) -> int:
        """Process one validated batch. Returns count processed."""
        pending = await self._fetch_page(limit=self._batch_size)
        if not pending:
            return 0
        if seen_ids is not None:
            ids = {row["id"] for row in pending}
            if ids & seen_ids:
                raise OutboxBatchError("Repeated outbox ID during drain")
            seen_ids.update(ids)
        settlement_failed = False
        publish_uncertain = False
        for row in pending:
            try:
                await self._publish(row)
            except _PublishUncertainError:
                publish_uncertain = True
                logger.warning("outbox_publish_outcome_unknown", event_id=row["id"])
                continue
            except Exception as exc:  # noqa: BLE001 — isolate failures of independent events
                # Persist only a stable category, never arbitrary upstream error
                # messages, event payloads or backend details.
                reason = (
                    "unregistered_event_type"
                    if isinstance(exc, _UnregisteredEventError)
                    else "publish_failed"
                )
                try:
                    await self._store.mark_failed(row["id"], reason)
                except Exception as mark_exc:  # noqa: BLE001 — finish the batch before reporting unknown outcome
                    settlement_failed = True
                    logger.error(
                        "outbox_dead_letter_failed",
                        event_id=row["id"],
                        error_type=type(mark_exc).__name__,
                    )
                logger.warning(
                    "outbox_event_failed",
                    event_id=row["id"],
                    error_type=type(exc).__name__,
                )
                continue

            try:
                await self._store.mark_delivered(row["id"])
            except Exception as exc:  # noqa: BLE001 — publication may already have succeeded
                settlement_failed = True
                logger.error(
                    "outbox_delivery_status_unknown",
                    event_id=row["id"],
                    error_type=type(exc).__name__,
                )
        logger.debug("outbox_batch_processed", count=len(pending))
        if settlement_failed:
            raise OutboxSettlementError("Outbox status update has unknown outcome")
        if publish_uncertain:
            raise OutboxPublishOutcomeError("Outbox publication has unknown outcome")
        return len(pending)


__all__ = [
    "OutboxBatchError",
    "OutboxDrainLimitError",
    "OutboxLifecycleError",
    "OutboxPublishOutcomeError",
    "OutboxPublisher",
    "OutboxSettlementError",
]
