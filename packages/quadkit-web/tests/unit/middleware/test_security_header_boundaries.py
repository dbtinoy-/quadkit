"""Security middleware must never generate invalid HTTP header names or values."""

from __future__ import annotations

from typing import Any

import pytest

from quadkit.web.middleware.security import DocsCSPMiddleware, SecurityHeadersMiddleware
from quadkit.web.security.config import CrossOriginConfig, CSPConfig, SecurityConfig


async def _run(middleware: Any, path: str = "/") -> list[dict[str, Any]]:
    sent = []

    async def send(message):
        sent.append(message)

    async def receive():
        return {"type": "http.disconnect"}

    await middleware({"type": "http", "path": path}, receive, send)
    return sent


async def _app(scope: Any, receive: Any, send: Any) -> None:
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name", ["x-evil\r\nset-cookie", "has space", "bad:name", "", "é"]
)
async def test_invalid_custom_header_name_rejected_before_start(name):
    messages = []
    config = SecurityConfig(custom_headers={name: "value"})

    async def send(message):
        messages.append(message)

    with pytest.raises(ValueError, match="header name"):
        await SecurityHeadersMiddleware(_app, config)(
            {"type": "http", "path": "/"}, None, send
        )
    assert messages == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field",
    ["csp", "permissions", "referrer", "embedder", "opener", "resource", "custom"],
)
async def test_invalid_generated_values_rejected_before_start(field):
    config = SecurityConfig(custom_headers={"x-safe": "value"})
    if field == "csp":
        config.csp = CSPConfig(
            enabled=True, directives={"default-src": "'self'\r\nx-evil: yes"}
        )
    elif field == "permissions":
        config.permissions_policy = {"camera": "()\r\nx-evil: yes"}
    elif field == "referrer":
        config.referrer_policy = "same-origin\r\nx-evil: yes"
    elif field in ("embedder", "opener", "resource"):
        config.cross_origin = CrossOriginConfig(enabled=True)
        setattr(config.cross_origin, field + "_policy", "same-origin\nattack")
    else:
        config.custom_headers = {"x-safe": "value\x00attack"}
    messages = []

    async def send(message):
        messages.append(message)

    with pytest.raises(ValueError, match="header value"):
        await SecurityHeadersMiddleware(_app, config)(
            {"type": "http", "path": "/"}, None, send
        )
    assert messages == []


@pytest.mark.asyncio
async def test_custom_crlf_compatibly_sanitized():
    config = SecurityConfig(custom_headers={"X-Custom": "one\r\ntwo"})
    messages = await _run(SecurityHeadersMiddleware(_app, config))
    assert (b"x-custom", b"one  two") in messages[0]["headers"]


@pytest.mark.asyncio
async def test_docs_policy_injection_rejected_on_docs_path_only():
    middleware = DocsCSPMiddleware(_app, ("/docs",), "default-src 'self'\r\nx-evil: 1")
    with pytest.raises(ValueError, match="header value"):
        await _run(middleware, "/docs")
    assert (await _run(middleware, "/other"))[0]["status"] == 200


def test_real_starlette_stack_emits_valid_generated_headers():
    from starlette.applications import Starlette
    from starlette.responses import PlainTextResponse
    from starlette.routing import Route
    from starlette.testclient import TestClient

    async def endpoint(request):
        return PlainTextResponse("ok")

    app = Starlette(routes=[Route("/", endpoint)])
    app.add_middleware(
        SecurityHeadersMiddleware,
        config=SecurityConfig(custom_headers={"X-Test": "ok"}),
    )
    with TestClient(app) as client:
        response = client.get("/")
    assert response.status_code == 200
    assert response.headers["x-test"] == "ok"
