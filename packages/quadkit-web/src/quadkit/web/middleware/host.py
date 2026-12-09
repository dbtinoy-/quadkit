"""Host-header validation middleware.

Rejects requests whose ``Host`` header does not match the configured
``SecurityConfig.allowed_hosts`` allowlist. Host-header poisoning enables
cache poisoning, password-reset link injection, and DNS-rebinding style
attacks — validation must fail closed.

Entries may describe a whole domain (``.example.com`` or ``*.example.com``)
so run-time-assigned hosts — platform preview domains, autoscaling fleets —
do not have to be enumerated in advance.

An empty allowlist rejects every request, so the middleware is only wired by
``MiddlewareSetup`` when ``allowed_hosts`` is non-empty (the production
validator requires a non-empty list; in non-production deployments host
validation is opt-in via ``SecurityConfig.allowed_hosts``).
"""

from __future__ import annotations

import ipaddress
import re
from typing import TYPE_CHECKING

_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")


def _valid_dns(host: str) -> bool:
    return 0 < len(host) <= 253 and all(
        _DNS_LABEL.fullmatch(label) for label in host.split(".")
    )


def _valid_ipv6(host: str) -> bool:
    if "%" in host:
        return False
    try:
        ipaddress.IPv6Address(host)
    except ValueError:
        return False
    return True


def _valid_port(port: str) -> bool:
    return (
        bool(port)
        and len(port) <= 5
        and port.isascii()
        and port.isdigit()
        and int(port) <= 65535
    )


if TYPE_CHECKING:
    from starlette.types import ASGIApp, Receive, Scope, Send


class HostValidationMiddleware:
    """ASGI middleware enforcing an explicit host allowlist.

    Entries are exact hostnames unless prefixed, in which case they match a
    domain and its subdomains on a label boundary (Django ``ALLOWED_HOSTS``
    semantics — the form most deployment platforms need, where the host is
    assigned at run time and cannot be enumerated ahead of time):

    * ``api.example.com`` matches only that host.
    * ``.example.com`` matches ``example.com`` and any subdomain.
    * ``*.example.com`` matches any subdomain, but not the apex itself.

    A bare ``*`` is refused: an allowlist that permits every host provides no
    protection and silently defeats the validator, so misconfiguration fails
    at construction instead of at request time.

    Args:
        app: The ASGI application to wrap.
        allowed_hosts: Hostnames permitted (compared lower-cased, port
            stripped). An empty list rejects all hosts (fail-closed).

    Raises:
        ValueError: If an entry is a bare ``*`` or an empty suffix such as
            ``"."`` / ``"*."``.
    """

    def __init__(self, app: ASGIApp, allowed_hosts: list[str]) -> None:
        self._app = app
        exact: set[str] = set()
        suffixes: list[tuple[str, bool]] = []
        for entry in allowed_hosts:
            host = entry.strip().lower()
            if host == "*":
                msg = (
                    "allowed_hosts entry '*' would accept every Host header; "
                    "list concrete hosts or a '.example.com' / '*.example.com' suffix"
                )
                raise ValueError(msg)
            if host.startswith("*."):
                suffix = host[2:]
                apex_allowed = False
            elif host.startswith("."):
                suffix = host[1:]
                apex_allowed = True
            else:
                if host.startswith("[") and host.endswith("]"):
                    host = host[1:-1]
                    if not _valid_ipv6(host):
                        raise ValueError(
                            "allowed_hosts contains an invalid IPv6 address"
                        )
                if not (_valid_dns(host) or _valid_ipv6(host)):
                    raise ValueError("allowed_hosts contains an invalid hostname")
                exact.add(host)
                continue
            if not suffix:
                msg = f"allowed_hosts entry {entry!r} has an empty domain suffix"
                raise ValueError(msg)
            if not _valid_dns(suffix):
                raise ValueError("allowed_hosts contains an invalid domain suffix")
            suffixes.append((suffix, apex_allowed))
        self._allowed_hosts = exact
        self._allowed_suffixes = tuple(suffixes)

    def _is_allowed(self, host: str) -> bool:
        """Return whether ``host`` matches an exact entry or a suffix entry."""
        if host in self._allowed_hosts:
            return True
        for suffix, apex_allowed in self._allowed_suffixes:
            if host == suffix:
                if apex_allowed:
                    return True
                continue
            # Label boundary: "evilexample.com" must not match "example.com".
            if host.endswith("." + suffix):
                return True
        return False

    @staticmethod
    def _extract_host(scope: Scope) -> str | None:
        """Return the lower-cased hostname (port stripped) or ``None``."""
        matches = [
            value for name, value in scope.get("headers", []) if name.lower() == b"host"
        ]
        if len(matches) != 1:
            return None
        try:
            host: str = matches[0].decode("ascii").lower()
        except UnicodeDecodeError:
            return None
        if not host or host != host.strip():
            return None
        if host.startswith("["):
            closing = host.find("]")
            if closing < 0:
                return None
            address, rest = host[1:closing], host[closing + 1 :]
            if not _valid_ipv6(address):
                return None
            if rest and (not rest.startswith(":") or not _valid_port(rest[1:])):
                return None
            return address
        if ":" in host:
            host, port = host.rsplit(":", 1)
            if not _valid_port(port):
                return None
        return host if _valid_dns(host) else None

    async def __call__(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
    ) -> None:
        """Validate the ``Host`` header before calling the wrapped app.

        Args:
            scope: The ASGI scope dictionary.
            receive: The ASGI receive callable.
            send: The ASGI send callable.
        """
        if scope.get("type") not in ("http", "websocket"):
            await self._app(scope, receive, send)
            return

        host = self._extract_host(scope)
        if host is None or not self._is_allowed(host):
            if scope.get("type") == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
            await self._reject(send)
            return

        await self._app(scope, receive, send)

    @staticmethod
    async def _reject(send: Send) -> None:
        """Send a plain 400 response."""
        body = b"400 Bad Request: invalid Host header"
        await send(
            {
                "type": "http.response.start",
                "status": 400,
                "headers": [
                    (b"content-type", b"text/plain; charset=utf-8"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


__all__ = ["HostValidationMiddleware"]
