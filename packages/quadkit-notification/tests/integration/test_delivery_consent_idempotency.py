"""Integration coverage for notification consent and idempotency flows."""

from __future__ import annotations

import pytest

from quadkit.contracts.mailer.types import MessageDeliveryReceipt
from quadkit.contracts.notification.errors import NotificationError
from quadkit.contracts.notification.types import DeliveryMessage
from quadkit.notification.delivery.dispatcher import NotificationDeliveryDispatcher
from quadkit.notification.delivery.stores import MemoryDeliveryStore
from quadkit.result import Ok, Result


class _RecordingChannel:
    channel = "email"

    def __init__(self) -> None:
        self.sent: list[DeliveryMessage] = []

    async def send(
        self, message: DeliveryMessage
    ) -> Result[MessageDeliveryReceipt, NotificationError]:
        self.sent.append(message)
        return Ok(
            MessageDeliveryReceipt(
                message_id=str(len(self.sent)),
                backend="test",
                channel="email",
            )
        )


class _ConsentByRecipient:
    def __init__(self, allowed: set[str]):
        self.allowed = allowed

    async def has_consent(
        self, *, channel: str, recipient: str, topic: str | None = None
    ) -> bool:
        return recipient in self.allowed


@pytest.mark.integration
@pytest.mark.asyncio
async def test_end_to_end_idempotent_delivery_flow() -> None:
    """Same idempotency key dedupes outbox rows and dispatches once per queued record."""
    store = MemoryDeliveryStore()
    channel = _RecordingChannel()
    dispatcher = NotificationDeliveryDispatcher(
        [channel], consent_checker=_ConsentByRecipient({"a@example.com"})
    )

    msg = DeliveryMessage(
        channel="email",
        recipient="a@example.com",
        subject="Hello",
        body="World",
        idempotency_key="evt-123",
    )
    id1 = await store.create_pending(msg)
    id2 = await store.create_pending(msg)
    assert id1 == id2

    due = await store.due_deliveries()
    assert len(due) == 1

    result = await dispatcher.send(due[0].message)
    assert result.is_ok()
    await store.mark_delivered(due[0].delivery_id)

    record = await store.get_delivery(id1)
    assert record is not None
    assert record.status.value == "delivered"
    assert len(channel.sent) == 1


@pytest.mark.integration
@pytest.mark.asyncio
async def test_end_to_end_consent_denied_blocks_dispatch() -> None:
    """Dispatcher denies delivery when consent is not granted; channel not called."""
    store = MemoryDeliveryStore()
    channel = _RecordingChannel()
    dispatcher = NotificationDeliveryDispatcher(
        [channel], consent_checker=_ConsentByRecipient({"allowed@example.com"})
    )

    delivery_id = await store.create_pending(
        DeliveryMessage(
            channel="email",
            recipient="blocked@example.com",
            body="Hi",
            idempotency_key="evt-456",
        )
    )
    record = await store.get_delivery(delivery_id)
    assert record is not None

    result = await dispatcher.send(record.message)
    assert result.is_err()
    err = result.unwrap_err()
    assert "consent" in str(err).lower()
    assert channel.sent == []
