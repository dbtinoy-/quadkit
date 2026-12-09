"""Tests for the shared SSRF URL-safety primitive (D1)."""

from __future__ import annotations

import ipaddress

import pytest

from quadkit.contracts.security import (
    HostResolver,
    collect_safe_addresses,
    is_safe_url_for_request,
    resolve_hostname,
)

PUBLIC_IP = ipaddress.ip_address("93.184.216.34")


def _public_resolver(
    hostname: str,
) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    return [PUBLIC_IP]


class TestSchemeAndStructure:
    def test_rejects_empty_url(self) -> None:
        assert is_safe_url_for_request("") is False

    def test_rejects_non_http_schemes(self) -> None:
        assert is_safe_url_for_request("ftp://example.com/x") is False
        assert is_safe_url_for_request("file:///etc/passwd") is False
        assert is_safe_url_for_request("data:text/plain,hi") is False
        assert is_safe_url_for_request("javascript:alert(1)") is False

    def test_rejects_missing_hostname(self) -> None:
        assert is_safe_url_for_request("https:///path") is False


class TestLiteralIpBlocklist:
    @pytest.mark.parametrize(
        "url",
        [
            "http://192.168.1.10/api",
            "http://10.0.0.1/api",
            "http://172.16.0.5/api",
            "http://127.0.0.1/api",
            "http://169.254.169.254/latest/meta-data/",
            "http://100.64.0.1/api",
        ],
    )
    def test_blocks_private_ipv4(self, url: str) -> None:
        assert is_safe_url_for_request(url) is False

    def test_blocks_ipv4_mapped_ipv6_private(self) -> None:
        assert is_safe_url_for_request("http://[::ffff:192.168.0.10]/api") is False

    def test_blocks_loopback_ipv6(self) -> None:
        assert is_safe_url_for_request("http://[::1]/api") is False

    def test_allows_public_ipv4(self) -> None:
        assert is_safe_url_for_request("http://93.184.216.34/api") is True

    def test_allows_public_ipv6(self) -> None:
        assert is_safe_url_for_request("http://[2606:4700:4700::1111]/") is True


class TestDnsResolution:
    def test_allows_hostname_resolving_to_public(self) -> None:
        assert (
            is_safe_url_for_request(
                "https://example.com/hook", resolver=_public_resolver
            )
            is True
        )

    def test_blocks_hostname_resolving_to_private(self) -> None:
        def resolver(hostname: str) -> list[ipaddress.IPv4Address]:
            return [ipaddress.ip_address("10.0.0.5")]

        assert (
            is_safe_url_for_request("https://evil.example/hook", resolver=resolver)
            is False
        )

    def test_blocks_hostname_with_any_private_addr(self) -> None:
        def resolver(
            hostname: str,
        ) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
            return [PUBLIC_IP, ipaddress.ip_address("192.168.0.1")]

        assert (
            is_safe_url_for_request("https://split.example/", resolver=resolver)
            is False
        )

    def test_fails_closed_when_resolution_raises(self) -> None:
        def resolver(hostname: str) -> list[ipaddress.ip_address]:
            raise OSError("NXDOMAIN")

        assert (
            is_safe_url_for_request("https://nope.example/", resolver=resolver) is False
        )

    def test_fails_closed_when_resolution_returns_nothing(self) -> None:
        assert (
            is_safe_url_for_request("https://none.example/", resolver=lambda _: [])
            is False
        )


class TestResolverShape:
    def test_is_a_type_alias(self) -> None:
        # Compile-time only; assert it imports and is importable.
        assert callable(resolve_hostname)
        assert HostResolver is not None


class TestAlternateIpv4LiteralEncodings:
    """Every ``inet_aton`` spelling of loopback must be rejected as a literal.

    Regression: ``ipaddress.ip_address`` accepts only dotted-quad IPv4, so
    ``127.1``, ``0177.0.0.1``, ``0x7f000001`` and ``2130706433`` all raised
    ``ValueError`` and were treated as *DNS names*. With resolution enabled the
    system resolver happened to catch them, but any caller that disabled it
    (mocked transport, offline validation) handed the literal to the
    connector, which resolves all four to ``127.0.0.1``.
    """

    @pytest.mark.parametrize(
        "host",
        [
            "2130706433",  # 32-bit integer
            "0177.0.0.1",  # octal octet
            "0x7f000001",  # hex
            "127.1",  # two-part: 127.0.0.1
            "127.0.1",  # three-part: 127.0.0.1
            "0",  # bare zero == 0.0.0.0
        ],
    )
    def test_loopback_spellings_are_rejected(self, host: str) -> None:
        """The literal is decoded and blocked, not treated as a hostname."""
        assert is_safe_url_for_request(f"http://{host}/") is False

    @pytest.mark.parametrize(
        "host",
        ["2130706433", "0177.0.0.1", "0x7f000001", "127.1"],
    )
    def test_loopback_spellings_rejected_even_with_dns_disabled(self, host: str) -> None:
        """The literal check must not depend on a DNS lookup happening.

        ``quadkit.http.validate_public_url(resolve_dns=False)`` is a supported
        mode for mocked transports. Treating these as DNS names there was the
        original bypass.
        """
        from quadkit.http import HTTPClientError, validate_public_url

        with pytest.raises(HTTPClientError):
            validate_public_url(f"http://{host}/", resolve_dns=False)

    def test_alternate_forms_of_public_addresses_are_allowed(self) -> None:
        """The parser must not reject legitimate inet_aton spellings wholesale.

        ``1.1.1`` is ``1.1.0.1`` -- public, so it must pass; only the *decoded*
        address decides.
        """
        addresses = collect_safe_addresses("http://1.1.1/")
        assert [str(a) for a in addresses] == ["1.1.0.1"]

    def test_overflowing_literal_fails_closed(self) -> None:
        """A malformed literal is an error, not an unresolvable hostname."""
        assert is_safe_url_for_request("http://1.2.3.256/") is False
        assert is_safe_url_for_request("http://999999999999/") is False


class TestNonGlobalRanges:
    """``is_global`` covers special-purpose ranges a hand-rolled list forgot."""

    @pytest.mark.parametrize(
        "ip",
        [
            "198.18.0.1",  # 198.18.0.0/15 benchmarking
            "192.0.0.1",  # 192.0.0.0/24 IETF protocol assignments
            "192.0.2.5",  # 192.0.2.0/24 TEST-NET-1
            "198.51.100.7",  # TEST-NET-2
            "203.0.113.9",  # TEST-NET-3
        ],
    )
    def test_special_purpose_ranges_are_blocked(self, ip: str) -> None:
        """Non-public ranges are refused even though they are 'reserved', not 'private'."""
        assert is_safe_url_for_request(f"http://{ip}/") is False

    def test_public_address_still_passes(self) -> None:
        """The stricter rule must not block genuinely public addresses."""
        assert is_safe_url_for_request("http://1.1.1.1/") is True


class TestInternalNamesAndCredentials:
    """Convention-internal suffixes and userinfo are refused before DNS."""

    @pytest.mark.parametrize(
        "host", ["localhost", "localhost.", "svc.internal", "printer.local", "x.home.arpa"]
    )
    def test_internal_suffixes_rejected_without_dns(self, host: str) -> None:
        """A split-horizon record resolving to a public IP is still internal."""
        assert is_safe_url_for_request(f"http://{host}/") is False

    def test_embedded_credentials_rejected(self) -> None:
        """``https://user:token@host/`` is refused, so tokens cannot leak into logs."""
        assert is_safe_url_for_request("https://user:secret@1.1.1.1/") is False


class TestInjectedResolverSeam:
    """``resolver=`` is a test seam, and it must not become a safety hole."""

    def test_injected_resolver_is_authoritative_for_the_name_check(self) -> None:
        """An injected resolver bypasses the *name* rule, so CI can use loopback.

        Several packages test the download path against an aiohttp test server
        on ``localhost`` while injecting a resolver that answers with a public
        address. Rejecting the name before consulting that resolver would make
        the seam unusable.
        """
        addresses = collect_safe_addresses(
            "http://testserver.localhost/asset", resolver=_public_resolver
        )
        assert addresses == [PUBLIC_IP]

    def test_injected_resolver_cannot_bless_a_private_address(self) -> None:
        """Skipping the name rule does not skip the address rule."""
        assert (
            is_safe_url_for_request(
                "http://evil.example/asset",
                resolver=lambda _host: [ipaddress.ip_address("169.254.169.254")],
            )
            is False
        )

    def test_empty_injected_resolution_fails_closed(self) -> None:
        """A resolver that answers with nothing is a failure, not a pass."""
        assert (
            is_safe_url_for_request("http://evil.example/a", resolver=lambda _h: [])
            is False
        )
