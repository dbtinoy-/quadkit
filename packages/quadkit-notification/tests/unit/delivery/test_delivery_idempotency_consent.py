"""Tests for notification delivery idempotency/dedupe and consent contracts."""

from __future__ import annotations

import pytest

from quadkit.contracts.mailer.types import MessageDeliveryReceipt
from quadkit.contracts.notification.delivery import DeliveryStoreProtocol
from quadkit.contracts.notification.errors import NotificationError
from quadkit.contracts.notification.protocols import NotificationConsentProtocol
from quadkit.contracts.notification.types import DeliveryMessage
from quadkit.notification.delivery.dispatcher import NotificationDeliveryDispatcher
from quadkit.notification.delivery.stores import MemoryDeliveryStore
from quadkit.result import Ok, Result


def test_delivery_message_idempotency_key_is_normalized() -> None:
    msg = DeliveryMessage(
        channel="email",
        recipient="a@example.com",
        body="hi",
        idempotency_key="  key-1  ",
    )
    assert msg.idempotency_key == "key-1"


def test_delivery_message_idempotency_key_rejects_empty() -> None:
    with pytest.raises(ValueError, match="idempotency_key"):
        DeliveryMessage(
            channel="email",
            recipient="a@example.com",
            body="hi",
            idempotency_key="   ",
        )


def test_delivery_message_idempotency_key_rejects_nul() -> None:
    with pytest.raises(ValueError, match="idempotency_key"):
        DeliveryMessage(
            channel="email",
            recipient="a@example.com",
            body="hi",
            idempotency_key="bad\x00key",
        )


@pytest.mark.asyncio
async def test_memory_delivery_store_dedupes_by_idempotency_key() -> None:
    store = MemoryDeliveryStore()
    assert isinstance(store, DeliveryStoreProtocol)
    msg1 = DeliveryMessage(
        channel="email",
        recipient="a@example.com",
        body="hello",
        idempotency_key="same-key",
    )
    msg2 = DeliveryMessage(
        channel="email",
        recipient="a@example.com",
        body="hello again",
        idempotency_key="same-key",
    )
    id1 = await store.create_pending(msg1)
    id2 = await store.create_pending(msg2)
    assert id1 == id2
    due = await store.due_deliveries()
    assert len(due) == 1
    assert due[0].message.idempotency_key == "same-key"


@pytest.mark.asyncio
async def test_memory_delivery_store_allows_distinct_idempotency_keys() -> None:
    store = MemoryDeliveryStore()
    id1 = await store.create_pending(
        DeliveryMessage(
            channel="email", recipient="a@example.com", body="a", idempotency_key="k1"
        )
    )
    id2 = await store.create_pending(
        DeliveryMessage(
            channel="email", recipient="a@example.com", body="b", idempotency_key="k2"
        )
    )
    assert id1 != id2
    assert len(await store.due_deliveries()) == 2


class _AllowAllConsent:
    async def has_consent(
        self, *, channel: str, recipient: str, topic: str | None = None
    ) -> bool:
        return True


class _DenyAllConsent:
    async def has_consent(
        self, *, channel: str, recipient: str, topic: str | None = None
    ) -> bool:
        return False


class _RecordingChannel:
    channel = "email"

    def __init__(self) -> None:
        self.sent: list[DeliveryMessage] = []

    async def send(
        self, message: DeliveryMessage
    ) -> Result[MessageDeliveryReceipt, NotificationError]:
        self.sent.append(message)
        return Ok(
            MessageDeliveryReceipt(message_id="1", backend="test", channel="email")
        )


@pytest.mark.asyncio
async def test_dispatcher_denies_when_consent_not_granted() -> None:
    ch = _RecordingChannel()
    dispatcher = NotificationDeliveryDispatcher([ch], consent_checker=_DenyAllConsent())
    assert isinstance(dispatcher._consent_checker, NotificationConsentProtocol)
    result = await dispatcher.send(
        DeliveryMessage(channel="email", recipient="a@example.com", body="hi")
    )
    assert result.is_err()
    assert "consent" in str(result.unwrap_err()).lower()
    assert ch.sent == []


@pytest.mark.asyncio
async def test_dispatcher_sends_when_consent_granted() -> None:
    ch = _RecordingChannel()
    dispatcher = NotificationDeliveryDispatcher(
        [ch], consent_checker=_AllowAllConsent()
    )
    result = await dispatcher.send(
        DeliveryMessage(channel="email", recipient="a@example.com", body="hi")
    )
    assert result.is_ok()
    assert len(ch.sent) == 1
