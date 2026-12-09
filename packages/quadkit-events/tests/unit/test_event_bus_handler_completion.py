"""Handler deadline identity and post-completion observer failures."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from quadkit.events.buses.event import EventBusImpl
from quadkit.events.config import EventBusConfig
from quadkit.events.exceptions import EventHandlerError
from quadkit.events.messages.event import Event


def bus_config():
    return EventBusConfig(
        parallel_dispatch=False,
        retry_failed_handlers=True,
        max_handler_retries=2,
        retry_delay_seconds=0.001,
        handler_timeout_seconds=1,
    )


@pytest.mark.asyncio
async def test_completion_hook_failure_does_not_repeat_successful_handler():
    hooks = Mock()

    async def call_action(name, **kwargs):
        if name == "event.handled":
            raise LookupError("private hook error")

    hooks.call_action = AsyncMock(side_effect=call_action)
    handler = AsyncMock()
    bus = EventBusImpl(config=bus_config(), hooks=hooks)
    bus.subscribe(Event, handler)
    try:
        assert (await bus.publish(Event())).is_ok()
        await bus.flush()
        handler.assert_awaited_once()
        handled_calls = [
            c for c in hooks.call_action.await_args_list if c.args[0] == "event.handled"
        ]
        assert len(handled_calls) == 1
        assert len(bus.dispatch_errors) == 1
        assert isinstance(bus.dispatch_errors[0], LookupError)
    finally:
        await bus.close()


@pytest.mark.asyncio
async def test_handler_failure_still_retries_then_fires_one_completion_hook():
    hooks = Mock(call_action=AsyncMock())
    handler = AsyncMock(side_effect=[OSError("first"), None])
    bus = EventBusImpl(config=bus_config(), hooks=hooks)
    bus.subscribe(Event, handler)
    try:
        assert (await bus.publish(Event())).is_ok()
        await bus.flush()
        assert handler.await_count == 2
        assert [c.args[0] for c in hooks.call_action.await_args_list].count(
            "event.handled"
        ) == 1
        assert bus.dispatch_errors == ()
    finally:
        await bus.close()


@pytest.mark.asyncio
async def test_handler_own_timeout_error_is_not_reported_as_bus_deadline():
    error = TimeoutError("handler's upstream timeout")
    handler = AsyncMock(side_effect=error)
    config = bus_config()
    config.retry_failed_handlers = False
    bus = EventBusImpl(config=config)
    with pytest.raises(EventHandlerError) as result:
        await bus._execute_handler(Event(), handler)
    assert result.value.__cause__ is error
    assert "handler's upstream timeout" in str(result.value)
    assert "timed out after" not in str(result.value)


@pytest.mark.asyncio
async def test_bus_deadline_marks_actual_timeout_and_cancels_handler():
    stopped = asyncio.Event()

    async def handler(event):
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    config = bus_config()
    config.retry_failed_handlers = False
    bus = EventBusImpl(config=config)
    with pytest.raises(EventHandlerError, match="timed out after 1"):
        await bus._execute_handler(Event(), handler)
    assert stopped.is_set()


@pytest.mark.asyncio
async def test_external_cancellation_propagates_and_does_not_retry():
    started, stopped = asyncio.Event(), asyncio.Event()
    calls = 0

    async def handler(event):
        nonlocal calls
        calls += 1
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    bus = EventBusImpl(config=bus_config())
    task = asyncio.create_task(bus._execute_handler(Event(), handler))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert calls == 1
    assert stopped.is_set()


@pytest.mark.asyncio
async def test_deadline_execution_keeps_handler_context_separate_from_hook():
    from contextvars import ContextVar

    value = ContextVar("handler-context", default="outer")
    seen = []

    async def handler(event):
        value.set("inner")

    async def call_action(name, **kwargs):
        if name == "event.handled":
            seen.append(value.get())

    bus = EventBusImpl(
        config=bus_config(), hooks=Mock(call_action=AsyncMock(side_effect=call_action))
    )
    await bus._execute_handler(Event(), handler)
    assert seen == ["outer"]
    assert value.get() == "outer"
