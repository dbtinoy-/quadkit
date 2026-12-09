"""Health output and retry logs omit exception messages."""

from unittest.mock import MagicMock

import pytest

import quadkit.events.buses._dispatch as dispatch
from quadkit.events.buses.event import EventBusImpl
from quadkit.events.config import EventBusConfig
from quadkit.events.messages.event import Event


@pytest.mark.asyncio
async def test_retry_logs_and_health_do_not_expose_handler_exception(monkeypatch):
    log = MagicMock()
    monkeypatch.setattr(dispatch, "logger", log)
    bus = EventBusImpl(
        config=EventBusConfig(
            retry_failed_handlers=True,
            max_handler_retries=1,
            retry_delay_seconds=0.001,
            parallel_dispatch=False,
        )
    )

    async def handler(event):
        raise ValueError("private-payload-secret")

    bus.subscribe(Event, handler)
    try:
        assert (await bus.publish(Event())).is_ok()
        await bus.flush()
        health = await bus.health_check()
        assert health.is_degraded()
        assert health.details["dispatch_error_count"] == 1
        assert health.details["dispatch_errors"] == ["EventHandlerError"]
        assert "private-payload-secret" not in repr(health.details) + repr(
            log.mock_calls
        )
        # Full diagnostics are intentionally still sensitive and require restricted access.
        assert "private-payload-secret" in str(bus.dispatch_errors[0])
    finally:
        await bus.close()
