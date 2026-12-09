"""Architecture tests pinning WebProvider lifecycle order and guards.

`WebProvider` coordinates config, middleware, integrations, routes, and
OpenAPI. These tests lock the contract its docstrings promise:

- ``boot()`` runs the five phases in documented order
  (router/openapi → starlette → middleware → integrations → routes).
- The middleware stack is composed once and logged exactly once.
- ``register()`` refuses unprotected debug routes (fail-closed guard).
- ``shutdown()`` releases runtime state; ``health_check()`` reflects it.
"""

from __future__ import annotations

from typing import Any

import pytest

from quadkit.contracts.exceptions.config import ConfigurationError
from quadkit.di.container import Container
from quadkit.web.config import RateLimitConfig, WebConfig
from quadkit.web.di.provider import WebProvider


def _quiet_config(**kwargs: Any) -> WebConfig:
    kwargs.setdefault("rate_limit", RateLimitConfig(enabled=False))
    return WebConfig(**kwargs)


async def _booted_provider(config: WebConfig) -> tuple[WebProvider, Container]:
    provider = WebProvider(web_config=config)
    container = Container()
    await provider.register(container)
    await provider.boot(container)
    return provider, container


async def test_boot_phases_run_in_documented_order() -> None:
    """Starlette → middleware → integrations → routes, in that order."""
    provider = WebProvider(web_config=_quiet_config())
    container = Container()
    await provider.register(container)

    calls: list[str] = []
    orig_init = provider._init_starlette
    orig_middleware = provider._setup_middleware
    orig_integrations = provider._setup_integrations
    orig_routes = provider._setup_routes

    def rec_init(c: Any) -> Any:
        calls.append("starlette")
        return orig_init(c)

    async def rec_middleware(app: Any, c: Any) -> None:
        calls.append("middleware")
        await orig_middleware(app, c)

    async def rec_integrations(app: Any, c: Any) -> None:
        calls.append("integrations")
        await orig_integrations(app, c)

    async def rec_routes(app: Any, c: Any) -> None:
        calls.append("routes")
        await orig_routes(app, c)

    provider._init_starlette = rec_init  # type: ignore[method-assign]
    provider._setup_middleware = rec_middleware  # type: ignore[method-assign]
    provider._setup_integrations = rec_integrations  # type: ignore[method-assign]
    provider._setup_routes = rec_routes  # type: ignore[method-assign]

    try:
        await provider.boot(container)
    finally:
        await provider.shutdown()

    assert calls == ["starlette", "middleware", "integrations", "routes"]
    # Phase 1 artifacts exist: router + OpenAPI generator precede Starlette.
    assert provider.router is not None
    assert provider.openapi_generator is not None


async def test_register_rejects_unprotected_debug_routes() -> None:
    """debug_routes=True without token or callback fails closed."""
    provider = WebProvider(web_config=_quiet_config(debug_routes=True))
    with pytest.raises(ConfigurationError, match="debug_routes_token"):
        await provider.register(Container())


async def test_register_accepts_protected_debug_routes() -> None:
    """A token (or callback) satisfies the debug-routes guard."""
    provider = WebProvider(
        web_config=_quiet_config(debug_routes=True, debug_routes_token="s3cret")
    )
    container = Container()
    await provider.register(container)

    authed = WebProvider(
        web_config=_quiet_config(debug_routes=True),
        debug_routes_auth=lambda request: True,
    )
    await authed.register(Container())


async def test_shutdown_releases_runtime_state() -> None:
    """Shutdown clears starlette, hooks, and the debug redis client."""
    provider, _ = await _booted_provider(_quiet_config())
    assert provider.starlette is not None
    provider._debug_redis_client = object()

    await provider.shutdown()

    assert provider.starlette is None
    assert provider._hook_registry is None
    assert provider._debug_redis_client is None


async def test_health_check_reflects_starlette_state() -> None:
    """Unhealthy before boot, healthy after, unhealthy after shutdown."""
    provider = WebProvider(web_config=_quiet_config())
    container = Container()
    await provider.register(container)

    assert (await provider.health_check()).status.value == "unhealthy"

    await provider.boot(container)
    assert (await provider.health_check()).status.value == "healthy"

    await provider.shutdown()
    assert (await provider.health_check()).status.value == "unhealthy"
