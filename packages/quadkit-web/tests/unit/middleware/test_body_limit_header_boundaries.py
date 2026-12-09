"""Declared body limits must not be bypassed by duplicate or huge headers."""

from unittest.mock import AsyncMock

import pytest

from quadkit.web.middleware.body_limit import RequestBodySizeLimitMiddleware


@pytest.mark.parametrize("value", [0, -1, True, 1.5, "100", None, 2**63])
def test_invalid_body_size_fails_at_construction(value):
    with pytest.raises(ValueError, match="max_body_size"):
        RequestBodySizeLimitMiddleware(AsyncMock(), value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "headers",
    [
        [(b"content-length", b"17"), (b"content-length", b"1")],
        [(b"CONTENT-LENGTH", b"00017")],
        [(b"content-length", b"9" * 10000)],
        [(b"content-length", b"+17")],
    ],
)
async def test_oversized_declarations_never_reach_application(headers):
    app = AsyncMock()
    receive = AsyncMock()
    send = AsyncMock()
    await RequestBodySizeLimitMiddleware(app, 16)(
        {"type": "http", "headers": headers}, receive, send
    )
    app.assert_not_awaited()
    receive.assert_not_awaited()
    assert send.await_args_list[0].args[0]["status"] == 413
    assert send.await_count == 2


@pytest.mark.asyncio
async def test_enormous_leading_zeros_do_not_turn_small_length_into_oversize():
    app = AsyncMock()
    receive = AsyncMock()
    send = AsyncMock()
    headers = [(b"content-length", b"0" * 10000 + b"16")]
    await RequestBodySizeLimitMiddleware(app, 16)(
        {"type": "http", "headers": headers}, receive, send
    )
    app.assert_awaited_once()
    send.assert_not_awaited()
