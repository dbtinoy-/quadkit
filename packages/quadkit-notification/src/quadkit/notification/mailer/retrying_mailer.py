"""RetryingMailer — exponential back-off retry decorator for any MailerProtocol."""

from __future__ import annotations

import asyncio
import math
from typing import TYPE_CHECKING, Any

from quadkit.contracts.mailer.errors import MailerError
from quadkit.contracts.mailer.types import EmailMessage, MessageDeliveryReceipt
from quadkit.logging import get_logger, safe_error_type
from quadkit.notification.delivery._email_snapshot import snapshot_retry_email
from quadkit.notification.delivery._validation import (
    nonnegative_finite,
    nonnegative_integer,
    representable_future,
)
from quadkit.result import Err

if TYPE_CHECKING:
    from quadkit.contracts.core.result import Result
    from quadkit.contracts.mailer.protocols import MailerProtocol
    from quadkit.contracts.notification.delivery import DeliveryStoreProtocol

logger = get_logger(__name__)
_MAX_INLINE_ATTEMPTS = 1024


def _lease_for_policy(max_attempts: int, base_delay: float) -> float:
    """Validate inline settings and compute the planned backoff in constant time."""
    if (
        not nonnegative_integer(max_attempts)
        or not 1 <= max_attempts <= _MAX_INLINE_ATTEMPTS
    ):
        raise ValueError("max_attempts must be an integer from 1 to 1024")
    if not nonnegative_finite(base_delay):
        raise ValueError("base_delay must be a finite nonnegative number")
    try:
        total = math.ldexp(float(base_delay), max_attempts - 1) - float(base_delay)
        lease = max(300.0, total + 30.0)
        if not math.isfinite(lease) or not representable_future(lease):
            raise ValueError("inline retry lease must fit a future timestamp")
    except OverflowError:
        raise ValueError("inline retry lease must fit a future timestamp") from None
    return lease


def _safe_log(level: str, event: str, **fields: Any) -> None:
    try:
        getattr(logger, level)(event, **fields)
    except Exception:  # noqa: BLE001 — observability must not change delivery results
        pass


class RetryingMailer:
    """A decorator that wraps any :class:`~quadkit.contracts.mailer.protocols.MailerProtocol`
    with exponential back-off retry and persistent delivery tracking.

    Each send is assigned a stable ``delivery_id`` (UUID4). Every attempt is
    recorded via :class:`~quadkit.contracts.notification.delivery.DeliveryStoreProtocol`
    so that delivery history is preserved for auditing and dead-letter inspection.

    Retry behaviour:
    - Retries only on *raised* exceptions (infrastructure failures: SMTP timeouts,
      network errors, auth failures). These are the recoverable transient failures
      the retry pattern targets.
    - ``Err(MailerError)`` returns from the inner mailer are *not* retried — they
      represent expected terminal delivery failures (bounced, rejected) per the
      ``MailerProtocol`` contract.
    - After exhausting all attempts the final failure is logged, recorded as
      ``mark_failed(final=True)``, and returned as ``Err(MailerError)`` — never
      raised — to prevent cascading failures in notification flows.

    Args:
        inner: The underlying :class:`~quadkit.contracts.mailer.protocols.MailerProtocol`
            implementation to delegate to.
        delivery_store: Persistent store for delivery attempt tracking.
        max_attempts: Maximum number of send attempts. Defaults to ``3``.
        base_delay: Seconds to wait before the first retry. Each subsequent
            retry doubles the delay (exponential back-off). Defaults to ``1.0``.
    """

    def __init__(
        self,
        inner: MailerProtocol,
        delivery_store: DeliveryStoreProtocol,
        max_attempts: int = 3,
        base_delay: float = 1.0,
    ) -> None:
        _lease_for_policy(max_attempts, base_delay)
        self._inner = inner
        self._delivery_store = delivery_store
        self._max_attempts = max_attempts
        self._base_delay = base_delay

    async def send(
        self,
        message: EmailMessage,
    ) -> Result[MessageDeliveryReceipt, MailerError]:
        """Send an email with exponential back-off retry.

        Conforms to :class:`~quadkit.contracts.mailer.protocols.MailerProtocol`.

        Args:
            message: The fully-formed email message to deliver.

        Returns:
            ``Ok(MessageDeliveryReceipt)`` on acceptance by the backend.
            ``Err(MailerError)`` when all attempts are exhausted or the inner
            mailer returns a terminal delivery failure.
        """
        # Snapshot and validate the policy before any store or transport call.
        max_attempts = self._max_attempts
        base_delay = self._base_delay
        lease_seconds = _lease_for_policy(max_attempts, base_delay)
        message = snapshot_retry_email(message)
        delivery_id = await self._delivery_store.create_pending(
            snapshot_retry_email(message)
        )
        if (
            await self._delivery_store.claim_delivery(delivery_id, lease_seconds)
            is not True
        ):
            raise RuntimeError("newly created mail delivery could not be claimed")
        recipient = ", ".join(message.to)
        last_exc: Exception | None = None

        for attempt in range(1, max_attempts + 1):
            await self._delivery_store.record_attempt(
                delivery_id=delivery_id,
                recipient=recipient,
                subject=message.subject,
                attempt_number=attempt,
            )
            try:
                result: Result[
                    MessageDeliveryReceipt, MailerError
                ] = await self._inner.send(snapshot_retry_email(message))
            except Exception as exc:  # noqa: BLE001 — exception boundary: maps the driver error to a typed error
                last_exc = exc
                await self._delivery_store.complete_attempt(
                    delivery_id, attempt, outcome="failed", error=safe_error_type(exc)
                )
                _safe_log(
                    "warning",
                    "mail_attempt_failed",
                    delivery_id=delivery_id,
                    attempt=attempt,
                    max_attempts=max_attempts,
                    error_type=safe_error_type(exc),
                )
                if attempt < max_attempts:
                    delay = math.ldexp(float(base_delay), attempt - 1)
                    await asyncio.sleep(delay)
                continue

            if result.is_ok():
                await self._delivery_store.complete_attempt(
                    delivery_id, attempt, outcome="delivered"
                )
                await self._delivery_store.mark_delivered(delivery_id)
                _safe_log(
                    "info",
                    "mail_delivered",
                    delivery_id=delivery_id,
                    attempt=attempt,
                )
                return result

            # Err(MailerError) is an expected terminal refusal per MailerProtocol.
            mailer_err = result.unwrap_err()
            await self._delivery_store.complete_attempt(
                delivery_id,
                attempt,
                outcome="failed",
                error=safe_error_type(mailer_err),
            )
            await self._delivery_store.mark_failed(
                delivery_id=delivery_id,
                reason=safe_error_type(mailer_err),
                final=True,
            )
            _safe_log(
                "warning",
                "mail_delivery_rejected",
                delivery_id=delivery_id,
                attempt=attempt,
                error_type=safe_error_type(mailer_err),
            )
            return Err(
                MailerError(
                    "Mail delivery rejected",
                    backend="retrying",
                    details={"error_type": safe_error_type(mailer_err)},
                )
            )

        reason = safe_error_type(last_exc) if last_exc is not None else "UnknownError"
        await self._delivery_store.mark_failed(
            delivery_id=delivery_id,
            reason=reason,
            final=True,
        )
        _safe_log(
            "error",
            "mail_delivery_failed",
            delivery_id=delivery_id,
            total_attempts=max_attempts,
            error_type=reason,
        )
        return Err(
            MailerError(
                f"Delivery failed after {max_attempts} attempt(s)",
                backend="retrying",
            )
        )


__all__ = ["RetryingMailer"]
