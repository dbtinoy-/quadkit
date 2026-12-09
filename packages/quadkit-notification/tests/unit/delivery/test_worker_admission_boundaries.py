"""Fail closed on malformed retry policy, attempts and store decisions."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock

import pytest

from quadkit.contracts.mailer import EmailMessage
from quadkit.contracts.notification.delivery import DeliveryRecord, DeliveryStatus
from quadkit.contracts.notification.types import DeliveryMessage
from quadkit.notification.delivery.retry import DeferredRetryMailer
from quadkit.notification.delivery.worker import _retry_delay, flush_retries


def record(attempts=0):
    return DeliveryRecord(
        "id",
        DeliveryMessage("email", "a"),
        DeliveryStatus.PENDING,
        attempts,
        datetime.now(UTC),
    )


def setup_store(attempts=0, decision=True):
    store = Mock()
    store.due_deliveries = AsyncMock(return_value=[record(attempts)])
    store.claim_delivery = AsyncMock(return_value=decision)
    store.create_pending = AsyncMock(return_value="id")
    store.record_attempt = AsyncMock()
    return store


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", [None, 1, 0, "yes", object()])
async def test_worker_rejects_nonboolean_claim_before_dispatch(decision):
    store = setup_store(decision=decision)
    dispatcher = Mock(send=AsyncMock())
    with pytest.raises(RuntimeError, match="invalid decision"):
        await flush_retries(store, dispatcher)
    store.record_attempt.assert_not_awaited()
    dispatcher.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_worker_false_claim_skips():
    store = setup_store(decision=False)
    dispatcher = Mock(send=AsyncMock())
    assert await flush_retries(store, dispatcher) == 0
    dispatcher.send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", [None, False, 1, "yes", object()])
async def test_deferred_mailer_requires_true_claim(decision):
    store = setup_store(decision=decision)
    backend = Mock(send=AsyncMock())
    with pytest.raises(RuntimeError, match="could not be claimed"):
        await DeferredRetryMailer(backend, store).send(
            EmailMessage(to=["a@example.test"], subject="s", body="b")
        )
    store.record_attempt.assert_not_awaited()
    backend.send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("limit", True),
        ("limit", -1),
        ("limit", 1.5),
        ("max_attempts", True),
        ("max_attempts", 0),
        ("max_attempts", 2.5),
        ("base_delay", float("nan")),
        ("max_delay", float("inf")),
        ("lease_seconds", True),
        ("base_delay", -1),
        ("max_delay", "1"),
        ("lease_seconds", 10**400),
        ("lease_seconds", 1e100),
        ("max_delay", 1e100),
    ],
)
async def test_worker_invalid_settings_fail_before_store_access(field, value):
    store = setup_store()
    with pytest.raises(ValueError, match="must"):
        await flush_retries(store, Mock(), **{field: value})
    store.due_deliveries.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("attempts", [True, -1, 0.5, "1", None])
async def test_worker_invalid_persisted_attempts_rejected_before_claim(attempts):
    store = setup_store(attempts=attempts)
    with pytest.raises(ValueError, match="delivery attempts"):
        await flush_retries(store, Mock())
    store.claim_delivery.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "options",
    [
        {"max_retries": True},
        {"max_retries": 0},
        {"max_retries": 1.5},
        {"base_delay": float("nan")},
        {"base_delay": float("inf")},
        {"base_delay": True},
        {"base_delay": 0},
        {"base_delay": 1e100},
    ],
)
async def test_deferred_invalid_policy_fails_before_write(options):
    store = setup_store()
    with pytest.raises(ValueError, match="must"):
        await DeferredRetryMailer(Mock(), store, **options).send(
            EmailMessage(to=["a@example.test"], subject="s", body="b")
        )
    store.create_pending.assert_not_awaited()


def test_exponential_backoff_saturates_without_large_integer_overflow():
    assert _retry_delay(10**100, 1, 300) == 300
    assert _retry_delay(5, 2, 300) == 32
    assert _retry_delay(10, 2, 300) == 300


@pytest.mark.asyncio
async def test_real_store_extreme_attempt_schedules_at_cap(monkeypatch):
    from quadkit.notification.delivery.stores import MemoryDeliveryStore
    from quadkit.primitives import clock
    from quadkit.result import Err

    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(clock, "now", lambda: now)
    store = MemoryDeliveryStore()
    delivery_id = await store.create_pending(DeliveryMessage("email", "a"))
    store._state[delivery_id]["attempts"] = 10000
    dispatcher = Mock(send=AsyncMock(return_value=Err(RuntimeError("private"))))
    assert (
        await flush_retries(
            store, dispatcher, max_attempts=10002, base_delay=1, max_delay=15
        )
        == 0
    )
    state = await store.get_delivery(delivery_id)
    assert state.status == DeliveryStatus.RETRYING
    assert state.attempts == 10001
    assert state.last_error == "RuntimeError"
    assert (state.retry_after - state.created_at).total_seconds() == 15
