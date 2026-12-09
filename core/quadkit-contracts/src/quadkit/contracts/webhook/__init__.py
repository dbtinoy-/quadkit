"""Webhook contracts — public surface."""

from __future__ import annotations

from quadkit.contracts.webhook.exceptions import WebhookError
from quadkit.contracts.webhook.protocols import (
    ConditionalWebhookDeleteProtocol,
    ConditionalWebhookDisableProtocol,
    ConditionalWebhookUpdateProtocol,
    WebhookDeadLetterCountProtocol,
    WebhookDeliveryServiceProtocol,
    WebhookDeliveryStoreProtocol,
    WebhookSubscriptionCountProtocol,
    WebhookSubscriptionStoreProtocol,
)
from quadkit.contracts.webhook.types import (
    DeliveryAttempt,
    DeliveryStatus,
    WebhookEvent,
    WebhookSubscription,
)

__all__ = [
    "ConditionalWebhookDeleteProtocol",
    "ConditionalWebhookDisableProtocol",
    "ConditionalWebhookUpdateProtocol",
    "DeliveryAttempt",
    "DeliveryStatus",
    "WebhookDeadLetterCountProtocol",
    "WebhookDeliveryServiceProtocol",
    "WebhookDeliveryStoreProtocol",
    "WebhookError",
    "WebhookEvent",
    "WebhookSubscription",
    "WebhookSubscriptionCountProtocol",
    "WebhookSubscriptionStoreProtocol",
]
