"""Retry worker for framework-owned queued notification deliveries."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

from quadkit.contracts.notification.delivery import DeliveryRecord
from quadkit.logging import get_logger, safe_error_type
from quadkit.notification.delivery._validation import (
    nonnegative_integer,
    positive_finite,
    representable_future,
)
from quadkit.primitives import clock

if TYPE_CHECKING:
    from quadkit.contracts.notification.delivery import DeliveryStoreProtocol
    from quadkit.contracts.notification.protocols import DeliveryDispatcherProtocol

logger = get_logger(__name__)


def _safe_log(level: str, event: str, **fields: Any) -> None:
    try:
        getattr(logger, level)(event, **fields)
    except Exception:  # noqa: BLE001 — observability must not change delivery state
        pass


def _retry_delay(attempt_number: int, base_delay: float, max_delay: float) -> float:
    """Compute capped exponential backoff for a failed attempt."""
    try:
        return min(math.ldexp(base_delay, max(0, attempt_number - 1)), max_delay)
    except OverflowError:
        return float(max_delay)


async def _record_failure(
    store: DeliveryStoreProtocol,
    record: DeliveryRecord,
    attempt_number: int,
    reason: str,
    *,
    max_attempts: int,
    base_delay: float,
    max_delay: float,
) -> None:
    """Persist one failed attempt and schedule it or move it to dead letter."""
    await store.complete_attempt(
        record.delivery_id,
        attempt_number,
        outcome="failed",
        error=reason,
    )
    if attempt_number >= max_attempts:
        await store.mark_failed(record.delivery_id, reason=reason)
        _safe_log(
            "error",
            "delivery_dead_lettered",
            delivery_id=record.delivery_id,
            channel=record.message.channel,
            attempts=attempt_number,
            error=reason,
        )
        return

    delay = _retry_delay(attempt_number, base_delay, max_delay)
    await store.schedule_retry(record.delivery_id, delay)
    _safe_log(
        "warning",
        "delivery_retry_scheduled",
        delivery_id=record.delivery_id,
        channel=record.message.channel,
        attempt=attempt_number,
        delay_seconds=delay,
        error=reason,
    )


async def flush_retries(
    store: DeliveryStoreProtocol,
    dispatcher: DeliveryDispatcherProtocol,
    limit: int = 50,
    *,
    max_attempts: int = 5,
    base_delay: float = 60.0,
    max_delay: float = 3600.0,
    lease_seconds: float = 300.0,
) -> int:
    """Deliver due messages through the registered framework channel dispatcher.

    A conditional lease reduces overlapping claims, but may expire while a
    send is still running; it does not fence side effects. Transport failures
    are isolated per message and scheduled with capped exponential backoff;
    exhausted rows become terminal dead letters. Failure diagnostics contain
    only the exception/error type, not the provider message. Database/store
    failures propagate so the scheduler can report a failed run.

    Args:
        store: Persistent delivery outbox.
        dispatcher: Channel dispatcher resolved from the application container.
        limit: Maximum due rows to inspect in this flush.
        max_attempts: Total attempts before terminal failure.
        base_delay: Delay before the first scheduled retry, in seconds.
        max_delay: Maximum backoff delay, in seconds.
        lease_seconds: Duration a worker owns a claimed row.

    Returns:
        Number of deliveries accepted by their channel during this flush.

    Raises:
        ValueError: If a retry/lease setting is outside its valid range.
    """
    if not nonnegative_integer(limit):
        raise ValueError("limit must be a nonnegative integer")
    if not nonnegative_integer(max_attempts) or max_attempts < 1:
        raise ValueError("max_attempts must be a positive integer")
    if not all(positive_finite(v) for v in (base_delay, max_delay, lease_seconds)):
        raise ValueError("retry delays and lease_seconds must be positive and finite")

    if not all(representable_future(v) for v in (max_delay, lease_seconds)):
        raise ValueError("retry maximum and lease_seconds must fit a future timestamp")

    due = await store.due_deliveries(limit)
    delivered = 0
    for record in due:
        if not nonnegative_integer(record.attempts):
            raise ValueError("delivery attempts must be a nonnegative integer")
        claimed = await store.claim_delivery(record.delivery_id, lease_seconds)
        if claimed is False:
            continue
        if claimed is not True:
            raise RuntimeError("delivery claim returned an invalid decision")

        if record.attempts >= max_attempts:
            await store.mark_failed(
                record.delivery_id,
                reason="maximum delivery attempts exhausted",
            )
            _safe_log(
                "error",
                "delivery_dead_lettered",
                delivery_id=record.delivery_id,
                channel=record.message.channel,
                attempts=record.attempts,
                error="Delivery attempts exhausted",
            )
            continue

        attempt_number = record.attempts + 1
        await store.record_attempt(
            record.delivery_id,
            recipient=record.message.recipient,
            subject=record.message.subject,
            attempt_number=attempt_number,
        )
        try:
            result = await dispatcher.send(record.message)
        except Exception as exc:  # noqa: BLE001 — isolate a single transport failure
            await _record_failure(
                store,
                record,
                attempt_number,
                safe_error_type(exc),
                max_attempts=max_attempts,
                base_delay=base_delay,
                max_delay=max_delay,
            )
            continue

        if result.is_ok():
            await store.complete_attempt(
                record.delivery_id,
                attempt_number,
                outcome="delivered",
            )
            await store.mark_delivered(record.delivery_id)
            delivered += 1
            _safe_log(
                "info",
                "delivery_accepted",
                delivery_id=record.delivery_id,
                channel=record.message.channel,
                attempt=attempt_number,
            )
            continue

        error = result.unwrap_err()
        reason = safe_error_type(error)
        await _record_failure(
            store,
            record,
            attempt_number,
            reason,
            max_attempts=max_attempts,
            base_delay=base_delay,
            max_delay=max_delay,
        )

    _safe_log(
        "debug",
        "delivery_flush_completed",
        due=len(due),
        delivered=delivered,
        finished_at=clock.now().isoformat(),
    )
    return delivered


__all__ = ["flush_retries"]
