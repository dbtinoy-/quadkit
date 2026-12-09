"""Webhook protocols: subscription store, delivery store, delivery service."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from quadkit.contracts.webhook.types import (
        DeliveryAttempt,
        DeliveryStatus,
        WebhookEvent,
        WebhookSubscription,
    )


@runtime_checkable
class WebhookSubscriptionStoreProtocol(Protocol):
    """Storage-agnostic CRUD for webhook subscriptions."""

    async def create(self, subscription: WebhookSubscription) -> None:
        """Persist a new subscription.

        Args:
            subscription: Subscription to store.
        """
        ...

    async def get(self, subscription_id: str) -> WebhookSubscription | None:
        """Return subscription by ID, or None.

        Args:
            subscription_id: UUID to look up.

        Returns:
            The subscription if found, else None.
        """
        ...

    async def list(
        self,
        *,
        active_only: bool = True,
        event_type: str | None = None,
        tenant_id: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[WebhookSubscription]:
        """List subscriptions matching filters.

        Use a stable order and honor offsets over filtered results; an empty
        page must indicate that no further results are available. Concurrent
        changes may still affect pagination unless the store provides a snapshot.

        Args:
            active_only: Only return active subscriptions.
            event_type: Exact event type to match; subscriptions with
                ``event_types=None`` match every type. ``None`` disables the filter.
            tenant_id: Filter by tenant.
            limit: Maximum results, a nonnegative integer.
            offset: Matching results to skip, a nonnegative integer.

        Returns:
            Filtered and paginated subscriptions.
        """
        ...

    async def update(self, subscription: WebhookSubscription) -> None:
        """Update an existing subscription.

        Args:
            subscription: Updated subscription data.
        """
        ...

    async def delete(self, subscription_id: str) -> None:
        """Remove a subscription.

        Args:
            subscription_id: UUID to remove.
        """
        ...


@runtime_checkable
class ConditionalWebhookUpdateProtocol(Protocol):
    """Optional atomic snapshot-based subscription replacement capability.

    Compare the persisted subscription fields against ``expected`` and update
    the existing row to ``updated`` in one conditional operation. Both objects
    must have the same ID and creation time. Never create a missing row.
    Return True if the comparison matched and the update was applied, False
    if missing or changed; failures and unknown outcomes must raise.
    """

    async def replace_if_unchanged(
        self, expected: WebhookSubscription, updated: WebhookSubscription
    ) -> bool:
        """Replace an unchanged subscription without creating a missing record."""
        ...


@runtime_checkable
class ConditionalWebhookDeleteProtocol(Protocol):
    """Optional atomic snapshot-based subscription deletion capability.

    Delete only if all persisted fields match ``expected`` in one conditional
    operation. Return True when deleted, False when missing or changed; failures
    and unknown outcomes must raise. Callers must supply an independent snapshot.
    Value comparison does not prevent exact-value ABA or fence other operations.
    """

    async def delete_if_unchanged(self, expected: WebhookSubscription) -> bool:
        """Delete a subscription whose persisted fields match the snapshot."""
        ...


@runtime_checkable
class ConditionalWebhookDisableProtocol(Protocol):
    """Optional atomic capability for deactivating an unchanged subscription.

    Compare all persisted subscription fields with the supplied snapshot and
    set only ``active`` to false as one conditional operation. Never create a
    missing row. Return True if changed, False on a mismatch or missing row;
    failures and unknown outcomes must raise.
    """

    async def disable_if_unchanged(self, expected: WebhookSubscription) -> bool:
        """Conditionally deactivate the active snapshot."""
        ...


@runtime_checkable
class WebhookDeliveryStoreProtocol(Protocol):
    """Storage for webhook delivery attempts and dead-letter queue."""

    async def record_attempt(self, attempt: DeliveryAttempt) -> None:
        """Persist a delivery attempt record.

        Args:
            attempt: Attempt to record.
        """
        ...

    async def get_attempts(
        self,
        *,
        subscription_id: str | None = None,
        event_id: str | None = None,
        status: DeliveryStatus | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[DeliveryAttempt]:
        """Query delivery attempts matching filters, newest-first.

        Args:
            subscription_id: Filter by subscription.
            event_id: Filter by event.
            status: Filter by delivery status.
            limit: Maximum results.
            offset: Results to skip.

        Returns:
            Matching attempts in newest-first order.
        """
        ...

    async def get_dead_letters(
        self,
        *,
        subscription_id: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[DeliveryAttempt]:
        """Return attempts in dead-letter status.

        Args:
            subscription_id: Optional filter by subscription.
            limit: Maximum results.
            offset: Results to skip.

        Returns:
            Dead-lettered attempts.
        """
        ...

    async def count_recent_failures(
        self,
        subscription_id: str,
        since: datetime,
    ) -> int:
        """Count failed attempts for a subscription since a given time.

        Args:
            subscription_id: Subscription to check.
            since: Count attempts after this timestamp.

        Returns:
            Count of failed attempts.
        """
        ...


@runtime_checkable
class WebhookDeadLetterCountProtocol(Protocol):
    """Optional exact single-read dead-letter count capability."""

    async def count_dead_letters(self, subscription_id: str | None = None) -> int:
        """Count all matching dead-letter attempts without a page-size cap."""
        ...


@runtime_checkable
class WebhookSubscriptionCountProtocol(Protocol):
    """Optional exact single-read subscription count capability."""

    async def subscription_counts(self) -> tuple[int, int]:
        """Return total and active counts from one read."""
        ...


@runtime_checkable
class WebhookDeliveryServiceProtocol(Protocol):
    """High-level protocol for dispatching webhook events."""

    async def dispatch(self, event: WebhookEvent) -> None:
        """Deliver an event to selected matching active subscriptions.

        Selection, pagination and tenant scoping depend on the implementation;
        callers must not assume complete fan-out, tenant isolation or revocation.

        Args:
            event: Event to deliver.
        """
        ...

    async def redeliver(self, attempt_id: str) -> Any:
        """Redeliver a failed or dead-lettered attempt.

        Returns ``Result[None, WebhookError]``. Typed as ``Any`` because
        ``Result`` lives in ``quadkit`` (not ``quadkit-contracts``).

        Args:
            attempt_id: ID of the attempt to redeliver.

        Returns:
            Result[None, WebhookError]
        """
        ...


__all__ = [
    "ConditionalWebhookDeleteProtocol",
    "ConditionalWebhookDisableProtocol",
    "ConditionalWebhookUpdateProtocol",
    "WebhookDeadLetterCountProtocol",
    "WebhookDeliveryServiceProtocol",
    "WebhookDeliveryStoreProtocol",
    "WebhookSubscriptionCountProtocol",
    "WebhookSubscriptionStoreProtocol",
]
