# quadkit-contracts/src/quadkit/contracts/notification/__init__.py
"""Notification protocols, types, and errors."""

from __future__ import annotations

from quadkit.contracts.notification.delivery import (
    DeliveryRecord,
    DeliveryStatus,
    DeliveryStoreProtocol,
)
from quadkit.contracts.notification.errors import NotificationError
from quadkit.contracts.notification.inbox import (
    IdempotentInboxStoreProtocol,
    InboxMessage,
    InboxStoreProtocol,
)
from quadkit.contracts.notification.protocols import (
    DeliveryChannelProtocol,
    DeliveryDispatcherProtocol,
    NotificationConsentProtocol,
    PushChannelProtocol,
    SMSChannelProtocol,
)
from quadkit.contracts.notification.types import (
    DeliveryMessage,
    PushMessage,
    SMSMessage,
)
from quadkit.contracts.notification.web_push import WebPushKeys, WebPushSubscription

__all__ = [
    "DeliveryChannelProtocol",
    "DeliveryDispatcherProtocol",
    "DeliveryMessage",
    "DeliveryRecord",
    "DeliveryStatus",
    "DeliveryStoreProtocol",
    "IdempotentInboxStoreProtocol",
    "InboxMessage",
    "InboxStoreProtocol",
    "NotificationConsentProtocol",
    "NotificationError",
    "PushChannelProtocol",
    "PushMessage",
    "SMSChannelProtocol",
    "SMSMessage",
    "WebPushKeys",
    "WebPushSubscription",
]
