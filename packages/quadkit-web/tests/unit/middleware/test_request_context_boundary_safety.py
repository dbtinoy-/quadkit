"""Request ID and trace output are safe and unambiguous at the ASGI boundary."""

import pytest

from quadkit.contracts.core.trace_context import (
    span_id_var,
    trace_flags_var,
    trace_id_var,
)
from quadkit.web.middleware.request_context import RequestContextMiddleware
from quadkit.web.middleware.tracing import extract_traceparent, inject_traceparent


@pytest.mark.parametrize(
    "header",
    [
        "ff-" + "a" * 32 + "-" + "b" * 16 + "-01",
        "01-" + "a" * 32 + "-" + "b" * 16 + "-01",
        "00-" + "0" * 32 + "-" + "b" * 16 + "-01",
        "00-" + "a" * 32 + "-" + "0" * 16 + "-01",
    ],
)
def test_invalid_or_unsupported_traceparent_is_rejected(header):
    assert extract_traceparent(header) is None


def test_invalid_context_values_do_not_emit_traceparent():
    tokens = [
        (trace_id_var, trace_id_var.set("a" * 32)),
        (span_id_var, span_id_var.set("b" * 16)),
        (trace_flags_var, trace_flags_var.set("01\r\ninjected")),
    ]
    try:
        assert inject_traceparent() is None
    finally:
        for variable, token in tokens:
            variable.reset(token)


@pytest.mark.asyncio
async def test_bad_inbound_bytes_and_state_do_not_produce_duplicate_headers():
    sent = []

    async def app(scope, receive, send):
        assert scope["state"]["request_id"] == "valid_id"
        assert scope["state"]["request_context"].tenant_id is None
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"X-Request-ID", b"bad\r\nvalue"),
                    (b"x-request-id", b"duplicate"),
                    (b"TraceParent", b"bad"),
                    (b"traceparent", b"bad2"),
                ],
            }
        )

    async def send(message):
        sent.append(message)

    async def receive():
        return {"type": "http.request"}

    scope = {
        "type": "http",
        "path": "/",
        "method": "GET",
        "state": {"request_id": "unsafe\r\nstate"},
        "headers": [
            (b"x-request-id", b"valid_id"),
            (b"traceparent", b"\xff"),
            (b"x-tenant-id", b"\xff"),
        ],
    }
    await RequestContextMiddleware(app)(scope, receive, send)
    headers = sent[0]["headers"]
    request_ids = [value for name, value in headers if name.lower() == b"x-request-id"]
    traces = [value for name, value in headers if name.lower() == b"traceparent"]
    assert request_ids == [b"valid_id"]
    assert len(traces) == 1
    assert extract_traceparent(traces[0].decode()) is not None


@pytest.mark.asyncio
async def test_bad_injected_generator_fails_before_application():
    class BadIDs:
        def generate(self):
            return "bad\r\nheader"

    async def app(scope, receive, send):
        raise AssertionError("application should not run")

    async def receive():
        return {"type": "http.request"}

    async def send(message):
        pass

    with pytest.raises(ValueError, match="generator returned an invalid"):
        await RequestContextMiddleware(app, ids=BadIDs())(
            {"type": "http", "headers": [], "method": "GET", "path": "/"}, receive, send
        )
