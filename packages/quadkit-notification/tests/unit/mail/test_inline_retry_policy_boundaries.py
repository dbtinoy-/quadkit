"""Inline retry policy validation occurs before side effects."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from quadkit.contracts.mailer import EmailMessage
from quadkit.notification.mailer.retrying_mailer import (
    RetryingMailer,
    _lease_for_policy,
)
from quadkit.result import Ok


def setup():
    backend = Mock(send=AsyncMock(return_value=Ok("accepted")))
    store = Mock(
        create_pending=AsyncMock(return_value="id"),
        claim_delivery=AsyncMock(return_value=True),
        record_attempt=AsyncMock(),
        complete_attempt=AsyncMock(),
        mark_delivered=AsyncMock(),
        mark_failed=AsyncMock(),
    )
    return backend, store


def message():
    return EmailMessage(to=["user@example.test"], subject="s", body="b")


@pytest.mark.parametrize("attempts", [0, -1, True, 1.5, "3", None, 1025, 10**400])
def test_invalid_attempts_rejected_before_any_store_access(attempts):
    backend, store = setup()
    with pytest.raises(ValueError, match="max_attempts"):
        RetryingMailer(backend, store, max_attempts=attempts)
    store.create_pending.assert_not_awaited()
    backend.send.assert_not_awaited()


@pytest.mark.parametrize(
    "delay", [-1, True, float("nan"), float("inf"), "1", None, 10**400]
)
def test_invalid_base_delay_rejected_before_any_store_access(delay):
    backend, store = setup()
    with pytest.raises(ValueError, match="base_delay"):
        RetryingMailer(backend, store, base_delay=delay)
    store.create_pending.assert_not_awaited()
    backend.send.assert_not_awaited()


@pytest.mark.parametrize(("attempts", "delay"), [(1024, 1), (2, 1e100), (1000, 1e-250)])
def test_unrepresentable_total_wait_is_rejected(attempts, delay):
    with pytest.raises(ValueError, match="retry lease"):
        _lease_for_policy(attempts, delay)


def test_valid_zero_and_exponential_policy_lease_calculations():
    assert _lease_for_policy(1024, 0) == 300
    assert _lease_for_policy(3, 1) == 300
    assert _lease_for_policy(3, 100) == 330


@pytest.mark.asyncio
async def test_mutated_invalid_policy_fails_before_persistence():
    backend, store = setup()
    mailer = RetryingMailer(backend, store)
    mailer._max_attempts = 0
    with pytest.raises(ValueError, match="max_attempts"):
        await mailer.send(message())
    store.create_pending.assert_not_awaited()
    backend.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_inflight_send_keeps_captured_policy_across_awaits():
    backend, store = setup()
    entered, release = asyncio.Event(), asyncio.Event()

    async def create(_):
        entered.set()
        await release.wait()
        return "id"

    store.create_pending.side_effect = create
    backend.send.side_effect = [RuntimeError("first"), Ok("accepted")]
    mailer = RetryingMailer(backend, store, max_attempts=2, base_delay=0)
    task = asyncio.create_task(mailer.send(message()))
    await asyncio.wait_for(entered.wait(), 2)
    mailer._max_attempts = 1
    mailer._base_delay = float("nan")
    release.set()
    assert (await task).is_ok()
    assert backend.send.await_count == 2
    store.claim_delivery.assert_awaited_once_with("id", 300.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["success", "retry", "failure"])
async def test_logger_failure_cannot_mask_delivery_result(monkeypatch, mode):
    from quadkit.notification.mailer import retrying_mailer

    backend, store = setup()
    logger = Mock()
    logger.info.side_effect = RuntimeError("logger")
    logger.warning.side_effect = RuntimeError("logger")
    logger.error.side_effect = RuntimeError("logger")
    monkeypatch.setattr(retrying_mailer, "logger", logger)
    if mode == "retry":
        backend.send.side_effect = [RuntimeError("transport"), Ok("accepted")]
    elif mode == "failure":
        backend.send.side_effect = RuntimeError("transport")
    result = await RetryingMailer(backend, store, max_attempts=2, base_delay=0).send(
        message()
    )
    assert result.is_err() if mode == "failure" else result.is_ok()
    if mode == "failure":
        store.mark_failed.assert_awaited_once()
    else:
        store.mark_delivered.assert_awaited_once()


@pytest.mark.asyncio
async def test_actual_schedule_and_lease_match_three_attempts(monkeypatch):
    from quadkit.notification.mailer import retrying_mailer

    backend, store = setup()
    backend.send.side_effect = [OSError("a"), OSError("b"), Ok("done")]
    sleep = AsyncMock()
    monkeypatch.setattr(retrying_mailer.asyncio, "sleep", sleep)
    result = await RetryingMailer(backend, store, max_attempts=3, base_delay=100).send(
        message()
    )
    assert result.is_ok()
    assert [call.args[0] for call in sleep.await_args_list] == [100, 200]
    store.claim_delivery.assert_awaited_once_with("id", 330)


@pytest.mark.asyncio
async def test_mutated_invalid_policy_does_not_create_real_sql_row(tmp_path):
    from quadkit.notification.delivery.stores import SqlDeliveryStore
    from quadkit.sql.providers.sqlite_provider import SQLiteProvider

    db = SQLiteProvider(str(tmp_path / "inline.sqlite"))
    await db.connect()
    try:
        store = SqlDeliveryStore(db)
        await store.initialize()
        backend, _ = setup()
        mailer = RetryingMailer(backend, store)
        mailer._base_delay = float("nan")
        with pytest.raises(ValueError, match="base_delay"):
            await mailer.send(message())
        assert await store.due_deliveries() == []
        backend.send.assert_not_awaited()
    finally:
        await db.disconnect()


@pytest.mark.asyncio
async def test_terminal_failure_survives_broken_logger(monkeypatch):
    from quadkit.contracts.mailer.errors import MailerError
    from quadkit.notification.mailer import retrying_mailer
    from quadkit.result import Err

    backend, store = setup()
    backend.send.return_value = Err(MailerError("private", backend="smtp"))
    logger = Mock()
    logger.warning.side_effect = RuntimeError("logging failed")
    monkeypatch.setattr(retrying_mailer, "logger", logger)
    result = await RetryingMailer(backend, store).send(message())
    assert result.is_err()
    assert "private" not in repr(result.unwrap_err())
    store.mark_failed.assert_awaited_once()
    assert backend.send.await_count == 1
