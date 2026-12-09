"""Retry snapshots, unsupported attachment admission, and observer isolation."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from quadkit.contracts.mailer import Attachment, EmailMessage
from quadkit.contracts.notification.types import DeliveryMessage
from quadkit.notification.delivery.dispatcher import NotificationDeliveryDispatcher
from quadkit.notification.delivery.mailer_channel import MailerDeliveryChannel
from quadkit.notification.delivery.retry import DeferredRetryMailer
from quadkit.notification.delivery.stores import MemoryDeliveryStore, SqlDeliveryStore
from quadkit.notification.delivery.worker import flush_retries
from quadkit.notification.mailer.retrying_mailer import RetryingMailer
from quadkit.result import Err, Ok


def email():
    return EmailMessage(
        to=["a@example.test"],
        subject="s",
        body="b",
        cc=["c@example.test"],
        headers={"X-Test": "original"},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapper", ["inline", "deferred", "memory", "sql"])
async def test_attachments_rejected_before_persistence_or_send(wrapper, tmp_path):
    from quadkit.sql.providers.sqlite_provider import SQLiteProvider

    db = None
    backend = Mock(send=AsyncMock())
    store = MemoryDeliveryStore()
    if wrapper == "sql":
        db = SQLiteProvider(str(tmp_path / "mail.sqlite"))
        await db.connect()
        store = SqlDeliveryStore(db)
    message = EmailMessage(
        to=["a@example.test"], subject="s", attachments=[Attachment("x.txt", b"secret")]
    )
    try:
        if wrapper == "inline":
            operation = RetryingMailer(backend, store).send(message)
        elif wrapper == "deferred":
            operation = DeferredRetryMailer(backend, store).send(message)
        else:
            operation = store.create_pending(message)
        with pytest.raises(ValueError, match="attachments"):
            await operation
        assert await store.due_deliveries() == []
        backend.send.assert_not_awaited()
    finally:
        if db:
            await db.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("with_consent", [False, True])
async def test_queued_attachment_option_refused_before_backend_or_consent(with_consent):
    backend = Mock(send=AsyncMock())
    checker = Mock(has_consent=AsyncMock(return_value=True))
    dispatcher = NotificationDeliveryDispatcher(
        [MailerDeliveryChannel(backend)], checker if with_consent else None
    )
    message = DeliveryMessage(
        "email",
        "a@example.test",
        "s",
        "b",
        metadata={"email": {"attachments": [{"filename": "lost.txt"}]}},
    )
    assert (await dispatcher.send(message)).is_err()
    backend.send.assert_not_awaited()
    checker.has_consent.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapper", ["inline", "deferred"])
async def test_caller_mutation_during_real_sql_write_does_not_change_initial_send_or_record(
    wrapper, tmp_path
):
    from quadkit.sql.providers.sqlite_provider import SQLiteProvider

    db = SQLiteProvider(str(tmp_path / "mail.sqlite"))
    await db.connect()
    try:
        store = SqlDeliveryStore(db)
        await store.initialize()
        original_create = store.create_pending
        entered, release = asyncio.Event(), asyncio.Event()

        async def delayed_create(message):
            entered.set()
            await release.wait()
            return await original_create(message)

        store.create_pending = delayed_create
        backend = Mock(send=AsyncMock(return_value=Ok("accepted")))
        mailer = (
            RetryingMailer(backend, store, base_delay=0)
            if wrapper == "inline"
            else DeferredRetryMailer(backend, store)
        )
        original = email()
        task = asyncio.create_task(mailer.send(original))
        await asyncio.wait_for(entered.wait(), 2)
        original.to[0] = "changed@example.test"
        original.cc.clear()
        original.headers["X-Test"] = "changed"
        release.set()
        assert (await task).is_ok()
        sent = backend.send.await_args.args[0]
        assert sent.to == ["a@example.test"]
        assert sent.cc == ["c@example.test"]
        assert sent.headers == {"X-Test": "original"}
        rows = await db.execute_query(
            "SELECT recipient, message FROM notification_delivery_state"
        )
        assert rows.rows[0]["recipient"] == "a@example.test"
        record_id = (
            await db.execute_query(
                "SELECT delivery_id FROM notification_delivery_state"
            )
        ).rows[0]["delivery_id"]
        record = await store.get_delivery(record_id)
        assert record.message.metadata["email"]["cc"] == ["c@example.test"]
        assert record.message.metadata["email"]["headers"] == {"X-Test": "original"}
    finally:
        await db.disconnect()


@pytest.mark.asyncio
async def test_inline_retries_get_fresh_snapshot_when_backend_mutates_first_attempt():
    seen = []

    async def send(message):
        seen.append((list(message.to), dict(message.headers)))
        message.to.append("intruder@example.test")
        message.headers["X-Test"] = "changed"
        if len(seen) == 1:
            raise OSError("private")
        return Ok("accepted")

    store = MemoryDeliveryStore()
    original = email()
    result = await RetryingMailer(
        Mock(send=send), store, max_attempts=2, base_delay=0
    ).send(original)
    assert result.is_ok()
    assert seen == [(["a@example.test"], {"X-Test": "original"})] * 2
    assert original.to == ["a@example.test"]


@pytest.mark.asyncio
async def test_deferred_policy_is_captured_before_store_await():
    store = MemoryDeliveryStore()
    original_create = store.create_pending
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed_create(message):
        entered.set()
        await release.wait()
        return await original_create(message)

    store.create_pending = delayed_create
    backend = Mock(send=AsyncMock(side_effect=OSError("private")))
    mailer = DeferredRetryMailer(backend, store, max_retries=2, base_delay=2)
    task = asyncio.create_task(mailer.send(email()))
    await asyncio.wait_for(entered.wait(), 2)
    mailer._max_retries = 1
    mailer._base_delay = float("nan")
    release.set()
    result = await task
    assert result.is_ok()
    record = await store.get_delivery(result.unwrap())
    assert record.status.value == "retrying"
    assert record.retry_after is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["success", "retry", "failure"])
async def test_deferred_logger_failure_cannot_hide_persisted_outcome(monkeypatch, mode):
    from quadkit.notification.delivery import retry

    logger = Mock()
    logger.info.side_effect = logger.warning.side_effect = logger.error.side_effect = (
        RuntimeError("broken")
    )
    monkeypatch.setattr(retry, "logger", logger)
    backend = Mock(
        send=AsyncMock(
            return_value=Ok("ok") if mode == "success" else Err(ValueError("private"))
        )
    )
    store = MemoryDeliveryStore()
    result = await DeferredRetryMailer(
        backend, store, max_retries=1 if mode == "failure" else 2
    ).send(email())
    assert result.is_err() == (mode == "failure")


@pytest.mark.asyncio
async def test_worker_logger_failures_do_not_stop_other_deliveries(monkeypatch):
    from quadkit.notification.delivery import worker

    logger = Mock()
    logger.info.side_effect = logger.warning.side_effect = logger.error.side_effect = (
        logger.debug.side_effect
    ) = RuntimeError("broken")
    monkeypatch.setattr(worker, "logger", logger)
    store = MemoryDeliveryStore()
    ids = [
        await store.create_pending(DeliveryMessage("email", f"{i}@example.test", "s"))
        for i in range(3)
    ]
    dispatcher = Mock(
        send=AsyncMock(side_effect=[Ok("ok"), Err(ValueError("private")), Ok("ok")])
    )
    assert await flush_retries(store, dispatcher, base_delay=1, max_delay=1) == 2
    assert [
        (await store.get_delivery(delivery_id)).status.value for delivery_id in ids
    ] == ["delivered", "retrying", "delivered"]


@pytest.mark.asyncio
async def test_sql_deferred_restart_replays_supported_email_and_rechecks_consent(
    tmp_path, monkeypatch
):
    from datetime import UTC, datetime, timedelta

    from quadkit.primitives import clock
    from quadkit.sql.providers.sqlite_provider import SQLiteProvider

    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(clock, "now", lambda: now)
    path = str(tmp_path / "replay.sqlite")
    db = SQLiteProvider(path)
    await db.connect()
    original = email()
    backend = Mock(send=AsyncMock(side_effect=OSError("offline")))
    result = await DeferredRetryMailer(
        backend, SqlDeliveryStore(db), base_delay=1
    ).send(original)
    assert result.is_ok()
    await db.disconnect()

    monkeypatch.setattr(clock, "now", lambda: now + timedelta(seconds=2))
    db = SQLiteProvider(path)
    await db.connect()
    try:
        checker = Mock(has_consent=AsyncMock(return_value=True))
        replay_backend = Mock(send=AsyncMock(return_value=Ok("accepted")))
        dispatcher = NotificationDeliveryDispatcher(
            [MailerDeliveryChannel(replay_backend)], checker
        )
        assert (
            await flush_retries(
                SqlDeliveryStore(db), dispatcher, base_delay=1, max_delay=1
            )
            == 1
        )
        replay = replay_backend.send.await_args.args[0]
        assert replay == original
        assert [c.kwargs["recipient"] for c in checker.has_consent.await_args_list] == [
            "a@example.test",
            "c@example.test",
        ]
    finally:
        await db.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("already_exhausted", [False, True])
async def test_worker_logger_failure_cannot_mask_dead_letter(
    monkeypatch, already_exhausted
):
    from quadkit.notification.delivery import worker

    logger = Mock()
    logger.error.side_effect = RuntimeError("broken")
    monkeypatch.setattr(worker, "logger", logger)
    store = MemoryDeliveryStore()
    delivery_id = await store.create_pending(
        DeliveryMessage("email", "a@example.test", "s")
    )
    if already_exhausted:
        store._state[delivery_id]["attempts"] = 1
    dispatcher = Mock(send=AsyncMock(return_value=Err(ValueError("private"))))
    assert await flush_retries(store, dispatcher, max_attempts=1) == 0
    assert (await store.get_delivery(delivery_id)).status.value == "failed"
    assert dispatcher.send.await_count == (0 if already_exhausted else 1)


@pytest.mark.asyncio
async def test_deferred_logger_cancellation_is_not_swallowed(monkeypatch):
    from quadkit.notification.delivery import retry

    logger = Mock()
    logger.info.side_effect = asyncio.CancelledError()
    monkeypatch.setattr(retry, "logger", logger)
    store = MemoryDeliveryStore()
    backend = Mock(send=AsyncMock(return_value=Ok("ok")))
    with pytest.raises(asyncio.CancelledError):
        await DeferredRetryMailer(backend, store).send(email())
    assert backend.send.await_count == 1
    assert len(store._state) == 1
    assert next(iter(store._state.values()))["status"] == "delivered"


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapper", ["inline", "deferred"])
@pytest.mark.parametrize(
    "mutation", ["recipient_type", "header_value", "header_injection"]
)
async def test_mutated_invalid_email_fails_before_store_and_backend(wrapper, mutation):
    message = email()
    if mutation == "recipient_type":
        message.to.append(1)
    elif mutation == "header_value":
        message.headers["X-Test"] = 1
    else:
        message.headers["X-Test"] = "ok\r\nBcc: victim@example.test"
    store = Mock(create_pending=AsyncMock())
    backend = Mock(send=AsyncMock())
    mailer = (
        RetryingMailer(backend, store)
        if wrapper == "inline"
        else DeferredRetryMailer(backend, store)
    )
    with pytest.raises((ValueError, TypeError)):
        await mailer.send(message)
    store.create_pending.assert_not_awaited()
    backend.send.assert_not_awaited()
