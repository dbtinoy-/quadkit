"""Inline mail retries do not disclose provider errors or recipients in diagnostics."""

from unittest.mock import AsyncMock, Mock

import pytest

from quadkit.contracts.mailer import EmailMessage
from quadkit.contracts.mailer.errors import MailerError
from quadkit.notification.delivery.stores import MemoryDeliveryStore
from quadkit.notification.mailer.retrying_mailer import RetryingMailer
from quadkit.result import Err


@pytest.mark.asyncio
@pytest.mark.parametrize("throws", [False, True])
async def test_provider_error_text_not_stored_returned_or_logged(throws, monkeypatch):
    from quadkit.notification.mailer import retrying_mailer

    log = Mock()
    monkeypatch.setattr(retrying_mailer, "logger", log)
    store = MemoryDeliveryStore()
    inner = Mock()
    inner.send = AsyncMock(
        side_effect=RuntimeError("private token") if throws else None,
        return_value=Err(MailerError("private token", backend="smtp")),
    )
    mailer = RetryingMailer(inner, store, max_attempts=2, base_delay=0)
    result = await mailer.send(
        EmailMessage(to=["private@example.test"], subject="s", body="b")
    )
    assert result.is_err()
    assert "private token" not in repr(result.unwrap_err())
    assert "private token" not in repr(store._attempts)
    assert "private token" not in repr(store._state)
    assert "private token" not in repr(log.mock_calls)
    assert "private@example.test" not in repr(log.mock_calls)
    assert inner.send.await_count == (2 if throws else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", [None, 1, "yes", object()])
async def test_claim_requires_exact_true_before_transport(decision):
    store = Mock()
    store.create_pending = AsyncMock(return_value="id")
    store.claim_delivery = AsyncMock(return_value=decision)
    inner = Mock(send=AsyncMock())
    with pytest.raises(RuntimeError, match="could not be claimed"):
        await RetryingMailer(inner, store).send(
            EmailMessage(to=["a@example.test"], subject="s", body="b")
        )
    inner.send.assert_not_awaited()
