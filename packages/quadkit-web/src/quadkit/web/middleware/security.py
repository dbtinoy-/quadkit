"""Security headers middleware for web applications.

Implements OWASP recommended security headers to protect against common vulnerabilities.
Consumes SecurityConfig directly from application.yaml structure.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from quadkit.logging import get_logger
from quadkit.web.security.config import (
    CrossOriginConfig,
    CSPConfig,
    CSRFConfig,
    HSTSConfig,
    SecurityConfig,
)
from quadkit.web.security.sanitization import HeaderSanitizer

logger = get_logger(__name__)


_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+\Z")


def _header_name(value: str) -> bytes:
    """Validate configured names as ASCII HTTP field-name tokens."""
    if not isinstance(value, str) or not _HEADER_NAME.fullmatch(value):
        raise ValueError("Invalid configured HTTP header name")
    return value.lower().encode("ascii")


def _header_value(value: str) -> bytes:
    """Reject response splitting and prohibited HTTP control characters."""
    if not isinstance(value, str) or any(
        (ord(char) < 32 and char != "\t") or ord(char) == 127 for char in value
    ):
        raise ValueError("Invalid configured HTTP header value")
    try:
        return value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("Invalid configured HTTP header value") from None


if TYPE_CHECKING:
    from starlette.types import ASGIApp, Receive, Scope, Send


class SecurityHeadersMiddleware:
    """Middleware to add security headers to all responses.

    Implements OWASP security best practices for HTTP headers.
    Consumes SecurityConfig directly from application.yaml.

    Usage:
        from quadkit.web.middleware.security import SecurityHeadersMiddleware
        from quadkit.web.security.config import SecurityConfig

        config = SecurityConfig(...)
        app.add_middleware(SecurityHeadersMiddleware, config=config)
    """

    def __init__(
        self,
        app: ASGIApp,
        config: SecurityConfig | None = None,
        enabled: bool = True,
    ):
        """Initialize security headers middleware.

        Args:
            app: ASGI application
            config: SecurityConfig from application.yaml
            enabled: Whether middleware is enabled
        """
        self.app = app
        self.enabled = enabled

        self.config = config or SecurityConfig()
        # Stateless helper, owned by this middleware instance so custom header
        # values are sanitised without a module-level shared object.
        self._header_sanitizer = HeaderSanitizer()

        if enabled:
            logger.info("Security headers middleware enabled")
            if self.config.hsts.enabled:
                logger.info("HSTS enabled - ensure HTTPS is configured")
        else:
            logger.warning("Security headers middleware disabled")

    def _build_csp_header(self) -> str:
        """Build Content-Security-Policy header value from directives."""
        if not self.config.csp.enabled:
            return ""
        return self.config.csp.build_header()

    def _build_hsts_header(self) -> str:
        """Build Strict-Transport-Security header value."""
        parts = [f"max-age={self.config.hsts.max_age}"]
        if self.config.hsts.include_subdomains:
            parts.append("includeSubDomains")
        if self.config.hsts.preload:
            parts.append("preload")
        return "; ".join(parts)

    def _build_permissions_policy_header(self) -> str:
        """Build Permissions-Policy header value."""
        policies = []
        for feature, allowlist in self.config.permissions_policy.items():
            policies.append(f"{feature}={allowlist}")
        return ", ".join(policies)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Add security headers to response."""
        if scope["type"] != "http" or not self.enabled:
            await self.app(scope, receive, send)
            return

        async def send_wrapper(message: Any) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                existing = {bytes(h[0]).lower() for h in headers}

                # Content-Security-Policy (preserve sub-app/route CSP if already set)
                if (
                    self.config.csp.enabled
                    and self.config.csp.directives
                    and b"content-security-policy" not in existing
                ):
                    csp = self._build_csp_header()
                    if csp:
                        headers.append((b"content-security-policy", _header_value(csp)))
                        existing.add(b"content-security-policy")

                # Custom headers from config dict — sanitize values before encoding
                # to prevent CRLF injection / response-splitting attacks. Empty
                # string values intentionally omit the header (e.g. setting
                # ``x-frame-options: ""`` lets CSP ``frame-ancestors`` govern framing).
                for header_name, header_value in self.config.custom_headers.items():
                    safe_value = self._header_sanitizer.sanitize_header_value(
                        str(header_value)
                    )
                    if not safe_value:
                        continue
                    name = _header_name(header_name)
                    if name not in existing:
                        headers.append((name, _header_value(safe_value)))
                        existing.add(name)

                # Strict-Transport-Security (only in production with HTTPS)
                if (
                    self.config.hsts.enabled
                    and b"strict-transport-security" not in existing
                ):
                    hsts = self._build_hsts_header()
                    headers.append((b"strict-transport-security", _header_value(hsts)))
                    existing.add(b"strict-transport-security")

                # Referrer-Policy (use referrer_policy field if not already in custom_headers)
                if (
                    self.config.referrer_policy
                    and "referrer-policy" not in self.config.custom_headers
                    and b"referrer-policy" not in existing
                ):
                    headers.append(
                        (
                            b"referrer-policy",
                            _header_value(self.config.referrer_policy),
                        ),
                    )
                    existing.add(b"referrer-policy")

                # Permissions-Policy
                if (
                    self.config.permissions_policy
                    and b"permissions-policy" not in existing
                ):
                    policy = self._build_permissions_policy_header()
                    headers.append((b"permissions-policy", _header_value(policy)))
                    existing.add(b"permissions-policy")

                # Cross-Origin policies
                if self.config.cross_origin.enabled:
                    if b"cross-origin-embedder-policy" not in existing:
                        headers.append(
                            (
                                b"cross-origin-embedder-policy",
                                _header_value(self.config.cross_origin.embedder_policy),
                            ),
                        )
                    if b"cross-origin-opener-policy" not in existing:
                        headers.append(
                            (
                                b"cross-origin-opener-policy",
                                _header_value(self.config.cross_origin.opener_policy),
                            ),
                        )
                    if b"cross-origin-resource-policy" not in existing:
                        headers.append(
                            (
                                b"cross-origin-resource-policy",
                                _header_value(self.config.cross_origin.resource_policy),
                            ),
                        )

                message["headers"] = headers

            await send(message)

        await self.app(scope, receive, send_wrapper)


class DocsCSPMiddleware:
    """Route-scoped Content-Security-Policy for the API docs pages.

    plans/09172026 H-03: the vendored docs UIs (Swagger UI, ReDoc) run under
    a strict ``'self'``-only policy — no ``unsafe-inline``/``unsafe-eval``,
    no third-party CDNs, ``connect-src 'self'`` — applied to the docs HTML
    pages and their assets. Other routes keep whatever policy the
    application configures (``web.security.csp``), so this never loosens or
    constrains user-served pages.

    Args:
        app: The wrapped ASGI application.
        docs_paths: URL prefixes the policy applies to (e.g. ``/docs``,
            ``/redoc``, ``/docs-static``).
        policy: The serialized CSP header value.
    """

    def __init__(
        self,
        app: ASGIApp,
        docs_paths: tuple[str, ...],
        policy: str,
    ) -> None:
        self.app = app
        self._docs_paths = tuple(p.rstrip("/") + "/" for p in docs_paths if p)
        # exact matches too ("/docs" without trailing slash)
        self._exact = tuple(p.rstrip("/") for p in docs_paths if p)
        self._policy = policy

    def _is_docs_path(self, path: str) -> bool:
        if path in self._exact:
            return True
        return any(path.startswith(prefix) for prefix in self._docs_paths)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        """Wrap send to attach the docs CSP header on matching responses."""
        if scope.get("type") != "http" or not self._is_docs_path(scope.get("path", "")):
            await self.app(scope, receive, send)
            return

        async def send_with_csp(message: Any) -> None:
            if message["type"] == "http.response.start":
                headers = [
                    h
                    for h in message.get("headers", [])
                    if bytes(h[0]).lower() != b"content-security-policy"
                ]
                headers.append(
                    (b"content-security-policy", _header_value(self._policy))
                )
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_with_csp)


def create_security_middleware(
    config: SecurityConfig,
    enabled: bool = True,
) -> dict[str, Any]:
    """Factory to create SecurityHeadersMiddleware kwargs from SecurityConfig.

    Returns kwargs dict suitable for Starlette's Middleware class:
        Middleware(SecurityHeadersMiddleware, **kwargs)
    """
    return {
        "config": config,
        "enabled": enabled,
    }


def create_development_config() -> SecurityConfig:
    """Create security headers config for development.

    More permissive CSP and disables HSTS.
    """
    return SecurityConfig(
        hsts=HSTSConfig(enabled=False),
        csp=CSPConfig(
            enabled=True,
            directives={
                "default-src": "'self'",
                "script-src": "'self' 'unsafe-inline' 'unsafe-eval' http://localhost:*",
                "script-src-elem": "'self' 'unsafe-inline' 'unsafe-eval' http://localhost:*",
                "style-src": "'self' 'unsafe-inline' http://localhost:*",
                "img-src": "'self' data: http: https: blob:",
                "font-src": "'self' data: http://localhost:*",
                "connect-src": "'self' http://localhost:* ws://localhost:* wss://localhost:*",
                "frame-ancestors": "'self' http://localhost:*",
            },
        ),
        cross_origin=CrossOriginConfig(enabled=False),
    )


def create_production_config() -> SecurityConfig:
    """Create security headers config optimized for production.

    More restrictive CSP, enables HSTS and CSRF.
    """
    return SecurityConfig(
        hsts=HSTSConfig(
            enabled=True,
            max_age=31536000,
            include_subdomains=True,
            preload=False,
        ),
        csp=CSPConfig(
            enabled=True,
            directives={
                "default-src": "'self'",
                "script-src": "'self'",
                "script-src-elem": "'self'",
                "style-src": "'self'",
                "img-src": "'self' https: data: blob:",
                "font-src": "'self' data:",
                "connect-src": "'self' wss: https:",
                "frame-ancestors": "'none'",
                "base-uri": "'self'",
                "form-action": "'self'",
                "upgrade-insecure-requests": "",
            },
        ),
        cross_origin=CrossOriginConfig(enabled=True),
        csrf=CSRFConfig(enabled=True),
    )


__all__ = [
    "SecurityHeadersMiddleware",
    "create_development_config",
    "create_production_config",
    "create_security_middleware",
]
