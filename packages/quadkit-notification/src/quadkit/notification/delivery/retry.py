"""DeferredRetryMailer — schedules mail retries instead of sleeping in-process."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from quadkit.logging import get_logger, safe_error_type
from quadkit.notification.delivery._email_snapshot import snapshot_retry_email
from quadkit.notification.delivery._validation import (
    nonnegative_integer,
    positive_finite,
    representable_future,
)
from quadkit.notification.delivery.exceptions import PermanentDeliveryFailure
from quadkit.result import Err, Ok, Result

if TYPE_CHECKING:
    from quadkit.contracts.notification.delivery import DeliveryStoreProtocol

logger = get_logger(__name__)


def _safe_log(level: str, event: str, **fields: Any) -> None:
    try:
        getattr(logger, level)(event, **fields)
    except Exception:  # noqa: BLE001 — observability must not change delivery state
        pass


class DeferredRetryMailer:
    """Schedule mail failures for the framework's durable retry worker.

    It wraps a raw mail backend rather than ``MailerProtocol`` so inline and
    deferred retry policies cannot accidentally nest.

    Args:
        backend: Raw backend with an async ``send`` method returning ``Result``.
        store: Durable delivery store for state and attempt history.
        max_retries: Total attempts for the paired ``flush_retries`` worker.
            Pass this value to the worker's ``max_attempts`` setting.
        base_delay: Base delay for capped exponential backoff. Pass the same
            value to the worker so the first deferred interval matches.
    """

    def __init__(
        self,
        backend: Any,
        store: DeliveryStoreProtocol,
        max_retries: int = 5,
        base_delay: float = 60.0,
    ) -> None:
        self._backend = backend
        self._store = store
        self._max_retries = max_retries
        self._base_delay = base_delay

    @property
    def backend(self) -> Any:
        """Return the raw mail backend used by the scheduled worker."""
        return self._backend

    @property
    def store(self) -> DeliveryStoreProtocol:
        """Return the delivery store used by this wrapper."""
        return self._store

    @property
    def max_retries(self) -> int:
        """Return the total attempts to configure on ``flush_retries``."""
        return self._max_retries

    @property
    def base_delay(self) -> float:
        """Return the first retry delay to configure on ``flush_retries``."""
        return self._base_delay

    async def send(self, message: Any) -> Result[str, PermanentDeliveryFailure]:
        """Attempt one send and persist the outcome or scheduled retry.

        Args:
            message: Email message passed to the raw backend.

        Returns:
            ``Ok(delivery_id)`` on acceptance or when a retry is scheduled;
            ``Err(PermanentDeliveryFailure)`` when the first failure is terminal
            under ``max_retries``. Later failures are terminalized by the worker.
        """
        max_retries = self._max_retries
        base_delay = self._base_delay
        if not nonnegative_integer(max_retries) or max_retries < 1:
            raise ValueError("max_retries must be a positive integer")
        if not positive_finite(base_delay):
            raise ValueError("base_delay must be positive and finite")
        if not representable_future(base_delay):
            raise ValueError("base_delay must fit a future timestamp")
        message = snapshot_retry_email(message)
        delivery_id = await self._store.create_pending(snapshot_retry_email(message))
        claimed = await self._store.claim_delivery(delivery_id)
        if claimed is not True:
            raise RuntimeError("newly created delivery could not be claimed")

        recipient_value = getattr(message, "to", None)
        recipient = ", ".join(recipient_value) if recipient_value else ""
        subject = str(getattr(message, "subject", ""))
        attempt_number = 1
        await self._store.record_attempt(
            delivery_id, recipient, subject, attempt_number
        )

        try:
            result = await self._backend.send(snapshot_retry_email(message))
        except Exception as exc:  # noqa: BLE001 — persist transport faults for retry
            reason = safe_error_type(exc)
            await self._store.complete_attempt(
                delivery_id, attempt_number, outcome="failed", error=reason
            )
            return await self._schedule_or_fail(
                delivery_id, attempt_number, reason, max_retries, base_delay
            )

        if result.is_ok():
            await self._store.complete_attempt(
                delivery_id, attempt_number, outcome="delivered"
            )
            await self._store.mark_delivered(delivery_id)
            _safe_log("info", "mail_delivered", delivery_id=delivery_id)
            return Ok(delivery_id)

        error = safe_error_type(result.unwrap_err())
        await self._store.complete_attempt(
            delivery_id, attempt_number, outcome="failed", error=error
        )
        return await self._schedule_or_fail(
            delivery_id, attempt_number, error, max_retries, base_delay
        )

    async def _schedule_or_fail(
        self,
        delivery_id: str,
        attempt_number: int,
        reason: str,
        max_retries: int,
        base_delay: float,
    ) -> Result[str, PermanentDeliveryFailure]:
        """Persist the deferred retry or terminal failure."""
        if attempt_number < max_retries:
            delay = base_delay * (2 ** (attempt_number - 1))
            await self._store.schedule_retry(delivery_id, delay)
            _safe_log(
                "warning",
                "mail_delivery_retry_scheduled",
                delivery_id=delivery_id,
                attempt=attempt_number,
                delay_seconds=delay,
                error=reason,
            )
            return Ok(delivery_id)

        await self._store.mark_failed(delivery_id, reason=reason)
        _safe_log(
            "error",
            "mail_delivery_permanently_failed",
            delivery_id=delivery_id,
            attempts=attempt_number,
            error=reason,
        )
        return Err(PermanentDeliveryFailure(delivery_id))


__all__ = ["DeferredRetryMailer"]
