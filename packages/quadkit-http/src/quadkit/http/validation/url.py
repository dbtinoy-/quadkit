"""URL and hostname validation utilities for quadkit.http.

This module is the ``quadkit.http``-flavoured front door to the **one**
URL-safety primitive in the framework:
:func:`quadkit.contracts.security.collect_safe_addresses`. That primitive is
stdlib-only so every extension package can share it, and it is the
implementation that has to stay correct — a second, subtly different copy is
how SSRF bypasses get shipped.

What this module adds is ergonomics and typing: failures are raised as
:class:`~quadkit.http.exceptions.HTTPClientError` (an infrastructure error
callers already catch) rather than a bare ``ValueError``, and
:func:`validate_public_url` keeps its historical keyword arguments.

Historically this file carried its *own* full implementation — separate CIDR
tables, separate DNS loop. That copy disagreed with the shared primitive in
both directions: it allowed the alternate IPv4 literal forms that
``inet_aton`` decodes to loopback (``127.1``, ``0177.0.0.1``, ``0x7f000001``,
``2130706433``) whenever DNS resolution was disabled, while
``collect_safe_addresses`` rejected them. It also used an ``is_global`` check
that caught non-public ranges the primitive's hand-rolled CIDR list missed.
Both are now fixed in the primitive, and this module holds no policy at all.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

from quadkit.contracts.security import collect_safe_addresses
from quadkit.http.exceptions import HTTPClientError

#: RFC-1123 hostname: dot-separated labels, no leading/trailing hyphen.
_HOSTNAME_PATTERN = re.compile(
    r"^(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)*"
    r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?$",
)

#: Dotted-quad IPv4, kept for :func:`validate_host`'s format check.
_IPV4_PATTERN = re.compile(
    r"^(?:(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)\.){3}"
    r"(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)$",
)


def validate_public_url(
    url: str,
    *,
    resolve_dns: bool = True,
    fail_on_dns_error: bool = True,
) -> None:
    """Validate that ``url`` is an ``http``/``https`` URL targeting a public host.

    Protects outbound HTTP fetchers (RSS, webhooks, OpenGraph scrapers) against
    Server-Side Request Forgery (SSRF) targeting loopback, RFC1918/ULA private
    ranges, cloud metadata link-local addresses (``169.254.169.254``), and
    internal DNS suffixes.

    The decision is delegated to
    :func:`quadkit.contracts.security.collect_safe_addresses`, so this function
    cannot drift from the gate that actually guards requests. In particular the
    alternate IPv4 literal forms are always decoded and rejected, whether or
    not DNS resolution runs.

    Args:
        url: Candidate outbound URL.
        resolve_dns: Resolve hostnames and verify every returned address is
            globally routable. When ``False`` no lookup happens and a DNS
            hostname is accepted on its literal merits only — which narrows
            the check to "do not resolve", never to "private targets are
            allowed".
        fail_on_dns_error: When ``True`` (default), raise ``HTTPClientError`` if
            DNS lookup fails; when ``False``, a hostname that cannot be
            resolved is accepted so mocked/offline transports can handle
            resolution themselves. Literal-IP and suffix checks are unaffected.

    Raises:
        HTTPClientError: When ``url`` is malformed, uses a non-HTTP(S) scheme,
            contains embedded credentials, or targets a non-public host/IP.
    """
    try:
        collect_safe_addresses(url, resolve_dns=resolve_dns)
    except ValueError as exc:
        message = str(exc)
        # ``fail_on_dns_error=False`` keeps the historical contract: an
        # unresolvable hostname is the transport's problem, not a safety
        # verdict. Every non-DNS failure still raises.
        if not fail_on_dns_error and message.startswith(
            ("Host could not be resolved", "Host resolved to no")
        ):
            return
        raise HTTPClientError(f"Unsafe outbound URL {url!r}: {message}") from None


def validate_url(url: str, require_scheme: bool = True) -> None:
    """Validate a URL string.

    Args:
        url: URL to validate.
        require_scheme: When ``True``, ``http``/``https`` scheme is required.

    Raises:
        HTTPClientError: If the URL is missing, malformed, or missing a required
            scheme.
    """
    if not url or not isinstance(url, str):
        raise HTTPClientError("URL must be a non-empty string")
    try:
        parsed = urlparse(url)
    except (ValueError, TypeError) as exc:
        raise HTTPClientError(f"Invalid URL format: {exc}") from exc
    if require_scheme and not parsed.scheme:
        raise HTTPClientError("URL must include scheme (http or https)")
    if not parsed.netloc and not parsed.path:
        raise HTTPClientError("URL must include a hostname or path")


def validate_host(host: str) -> None:
    """Validate a hostname or IPv4 address format.

    This is a *syntax* check only; it says nothing about whether the host is
    safe to connect to. For that, use :func:`validate_public_url`.

    Args:
        host: Hostname or IP address to validate.

    Raises:
        HTTPClientError: If the host is empty or has an invalid format.
    """
    if not host or not isinstance(host, str):
        raise HTTPClientError("Host must be a non-empty string")
    if _IPV4_PATTERN.match(host):
        return
    if not _HOSTNAME_PATTERN.match(host):
        raise HTTPClientError(f"Invalid hostname or IP address: {host!r}")


__all__ = [
    "validate_host",
    "validate_public_url",
    "validate_url",
]
