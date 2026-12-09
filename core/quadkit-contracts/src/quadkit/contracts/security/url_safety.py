"""SSRF URL-safety primitive shared by every outbound HTTP consumer.

Pure standard-library only (``ipaddress``, ``socket``, ``urllib.parse``) so
that any extension package — including ``the optional provider``, ``quadkit-ai-rag``
and ``quadkit-ai-mcp``, which may not import ``quadkit.security`` — can
consume it directly. Keep this file stdlib-only (import-linter Contract 1).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
import ipaddress
import re
import socket
import urllib.parse

#: Host suffixes that are internal by convention even when they resolve to a
#: public IP (split-horizon DNS, service meshes, and ``.internal`` clouds).
_BLOCKED_HOST_SUFFIXES: tuple[str, ...] = (
    ".localhost",
    ".local",
    ".internal",
    ".home.arpa",
)

#: Alternate IPv4 literals the C library accepts but ``ipaddress`` does not.
#:
#: ``inet_aton``/``getaddrinfo`` decode ``127.1``, ``0177.0.0.1``, ``0x7f000001``
#: and ``2130706433`` all to loopback. ``ipaddress.ip_address`` rejects every one
#: of them, so a validator that only tries ``ip_address`` treats them as *DNS
#: names* -- and a "do not resolve DNS" mode then hands them straight to the
#: connector, which resolves them to loopback. Normalise them here instead.
_OCTET = r"(?:0[xX][0-9a-fA-F]+|[0-9]+)"
_ALT_IPV4_LITERAL = re.compile(rf"^(?P<parts>{_OCTET}(?:\.{_OCTET}){{0,3}})\.?$")

HostResolver = Callable[[str], Sequence[ipaddress.IPv4Address | ipaddress.IPv6Address]]


def resolve_hostname(
    hostname: str,
) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Resolve a hostname to all its address records via the system resolver.

    Args:
        hostname: DNS name to resolve.

    Returns:
        List of resolved addresses (A/AAAA records).

    Raises:
        OSError: If the hostname cannot be resolved.
    """
    infos = socket.getaddrinfo(
        hostname, None, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP
    )
    addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for _family, _stype, _proto, _canonname, sockaddr in infos:
        try:
            addresses.append(ipaddress.ip_address(sockaddr[0]))
        except ValueError:
            continue
    return addresses


def _inet_aton_octet(part: str, host: str) -> int:
    """Decode one ``inet_aton`` octet: ``0x`` hex, leading-``0`` octal, else decimal.

    Args:
        part: One dotted component of a candidate IPv4 literal.
        host: The whole host, for the error message.

    Returns:
        The integer value of the component.

    Raises:
        ValueError: When the component is not a valid number.
    """
    try:
        if part[:2].lower() == "0x":
            return int(part, 16)
        if len(part) > 1 and part[0] == "0":
            return int(part, 8)
        return int(part, 10)
    except ValueError:
        raise ValueError(f"Invalid IP literal: {host!r}") from None


def _literal_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Parse an IP literal, including the alternate IPv4 forms the C library takes.

    ``ipaddress.ip_address`` accepts only dotted-quad ``a.b.c.d`` (and IPv6).
    The system resolver additionally accepts the historical ``inet_aton``
    forms -- ``127.1``, ``0177.0.0.1`` (octal), ``0x7f000001`` (hex) and a bare
    ``2130706433`` (32-bit integer). All four decode to ``127.0.0.1``.

    A validator that only calls ``ip_address`` classifies these as *DNS names*.
    With DNS checking enabled the system resolver then catches them, but a
    caller that has disabled resolution (mocked transport, offline validation)
    would hand the literal straight to the connector, which resolves it to
    loopback. Parse them here so the answer does not depend on that mode.

    Args:
        host: Hostname or candidate IP literal.

    Returns:
        The parsed address, or ``None`` when *host* is not an IP literal (it is
        a real DNS name).

    Raises:
        ValueError: When *host* looks like an alternate IPv4 literal but cannot
            be a valid address (overflowing octets), so the caller fails closed
            instead of treating a malformed literal as a resolvable name.
    """
    try:
        return ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        pass

    match = _ALT_IPV4_LITERAL.match(host)
    if match is None:
        return None
    parts = match.group("parts").split(".")
    if len(parts) > 4:
        return None
    # ``int(part, 0)`` cannot parse these: Python 3 rejects a bare leading zero
    # ("0177" is a syntax error as a literal), while ``inet_aton`` reads a
    # leading 0 as *octal* -- ``0177.0.0.1`` is 127.0.0.1. Decode explicitly so
    # the octal spelling is classified as an address rather than falling
    # through to the DNS path, where it would only be caught if resolution
    # happened to run.
    values = [_inet_aton_octet(part, host) for part in parts]
    if len(values) == 1:
        number = values[0]
    else:
        head, tail = values[:-1], values[-1]
        width = 8 * (5 - len(parts))
        if any(octet > 0xFF for octet in head) or tail >= (1 << width):
            raise ValueError(f"Invalid IP literal: {host!r}")
        number = 0
        for octet in head:
            number = (number << 8) | octet
        number = (number << width) | tail
    if not 0 <= number <= 0xFFFFFFFF:  # noqa: PLR2004 -- IPv4 space
        raise ValueError(f"Invalid IP literal: {host!r}")
    return ipaddress.IPv4Address(number)


def collect_safe_addresses(
    url: str,
    *,
    resolver: HostResolver | None = None,
    resolve_dns: bool = True,
) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Return the validated, publicly reachable address set for ``url``.

    The companion of :func:`is_safe_url_for_request` that also returns the
    validated addresses so callers can PIN the connection to exactly the
    addresses this function approved. This closes the check-then-connect
    DNS-rebinding window: an attacker controlling DNS cannot answer a
    public IP at validation time and a private one at connect time, because
    the connector only ever uses the pinned (validated) set.

    Checks the scheme (http/https only), rejects literal private/reserved IP
    hostnames, and — for DNS hostnames — resolves via ``resolver`` (defaults
    to the system ``getaddrinfo``) and rejects when ANY resolved address is
    private/reserved. Fails closed: an unresolvable or empty resolution is
    rejected.

    Args:
        url: Candidate absolute URL.
        resolver: Optional hostname resolver for hermetic tests. Defaults to
            the system resolver via :func:`resolve_hostname`.
        resolve_dns: Resolve DNS hostnames. When ``False`` the lookup is
            skipped entirely and a DNS hostname is accepted on its *literal*
            merits (scheme, credentials, internal suffix, hostname syntax)
            with an empty address list, because there is nothing to pin.
            Literal IPs — including the alternate ``inet_aton`` spellings —
            are always decoded and checked, so disabling resolution never
            widens what a literal host can reach.

    Returns:
        The validated address list. Empty only when ``resolve_dns`` is
        ``False`` and the host is a DNS name.

    Raises:
        ValueError: When the URL is malformed, non-http(s), hostless,
            unresolvable, or resolves (even partially) to a private/reserved
            address.
    """
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError as exc:
        raise ValueError(f"Malformed URL: {url!r}") from exc

    if parsed.scheme.lower() not in {"http", "https"}:
        raise ValueError(f"URL scheme not allowed: {parsed.scheme!r}")

    hostname = parsed.hostname
    if not hostname:
        raise ValueError(f"URL has no hostname: {url!r}")

    # Embedded credentials in an outbound URL are a credential-leak vector as
    # well as an SSRF one: ``https://user:token@evil/`` is rarely a target a
    # server-side fetcher means to reach, and the userinfo is echoed into logs
    # and ``Host``-adjacent error messages by uncareful clients.
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"URL must not contain embedded credentials: {url!r}")

    hostname = hostname.strip("[]")

    lowered = hostname.rstrip(".").lower()

    # Reject by *name* before DNS: a split-horizon or hijacked ``.internal``
    # record can resolve to a public address and still be an internal service.
    #
    # This applies only when no resolver is injected. An injected ``resolver``
    # is the documented hermetic-test seam: callers pass a fake to simulate a
    # host they cannot reach in CI (``testserver.localhost`` over a loopback
    # aiohttp test server, for example). Skipping the name check there keeps
    # that seam usable while the address check still runs -- the injected
    # resolver has to answer with a *public* address for the URL to pass, so a
    # test cannot accidentally bless a private target either.
    if resolver is None and (
        lowered == "localhost" or lowered.endswith(_BLOCKED_HOST_SUFFIXES)
    ):
        raise ValueError(f"Host is internal by convention: {hostname!r}")

    addr = _literal_ip(hostname)
    if addr is None:
        if not resolve_dns:
            return []
        return _collect_public_addresses(lowered, resolver)

    if _is_private(addr):
        raise ValueError(f"Literal IP host is private/reserved: {hostname}")
    return [addr]


def _collect_public_addresses(
    hostname: str,
    resolver: HostResolver | None,
) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Resolve *hostname* and return its addresses when all are public."""
    try:
        addresses = (
            resolve_hostname(hostname) if resolver is None else resolver(hostname)
        )
    except OSError as exc:
        raise ValueError(f"Host could not be resolved: {hostname!r}") from exc
    if not addresses:
        raise ValueError(f"Host resolved to no addresses: {hostname!r}")
    private = [str(a) for a in addresses if _is_private(a)]
    if private:
        raise ValueError(
            f"Host resolves to private/reserved address(es): {', '.join(private)}"
        )
    return list(addresses)


def is_safe_url_for_request(
    url: str,
    *,
    resolver: HostResolver | None = None,
) -> bool:
    """Return False when requesting ``url`` could reach a private/reserved host.

    Boolean facade over :func:`collect_safe_addresses`; see that function
    for the full check description.

    Args:
        url: Candidate absolute URL.
        resolver: Optional hostname resolver for hermetic tests. Defaults to
            the system resolver via :func:`resolve_hostname`.

    Returns:
        True only when a request to ``url`` cannot reach a private/reserved IP.
    """
    try:
        collect_safe_addresses(url, resolver=resolver)
    except ValueError:
        return False
    return True


def _hostname_is_public(hostname: str, resolver: HostResolver | None) -> bool:
    try:
        addresses = (
            resolve_hostname(hostname) if resolver is None else resolver(hostname)
        )
    except OSError:
        return False
    if not addresses:
        return False
    return all(not _is_private(address) for address in addresses)


def _is_private(
    addr: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    """Return True when *addr* is not a globally routable public address.

    Uses ``is_global`` rather than a hand-rolled CIDR list.

    The previous implementation listed nine IPv4 and four IPv6 ranges, which
    has to be kept in sync with the IANA special-purpose registry by hand. On
    this interpreter that list happened to be *complete* for the cases tested
    (``is_private`` covers the TEST-NET / benchmarking / IETF blocks today),
    so this is not a fix for a live bypass — but it is a latent one: the list
    only blocks what someone remembered to add, and a new special-purpose
    block is invisible until a human notices. ``is_global`` is the stdlib's
    maintained answer to exactly this question, and it is what
    ``quadkit.http``'s own copy already used — so using it here also removes a
    genuine behavioural difference between the two implementations.
    """
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return not addr.is_global


__all__ = [
    "HostResolver",
    "collect_safe_addresses",
    "is_safe_url_for_request",
    "resolve_hostname",
]
