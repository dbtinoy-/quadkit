"""Every configured OAuth provider reaches the composed auth bundle.

The auth bundle used to compose a dedicated Google provider and nothing else,
so a ``oauth2_providers`` row for any other provider sat in the configuration
(and in a generated application.yaml, where the canvas writes it) while no
service ever read it. An operator could enable GitHub, see the key in their own
config, and get no route at all.

These tests pin the composition contract rather than the provider internals:
Google keeps its dedicated provider, every other configured row is served by the
generic OAuth2 integration, and an empty placeholder configures neither.
"""

from __future__ import annotations

import pytest

from quadkit.auth.config import AuthConfig, JWTConfig
from quadkit.auth.di.bundle_provider import AuthBundleProvider
from quadkit.auth.di.sub_providers.oauth2_provider import OAuth2Provider

SECRET = "test-only-key-with-more-than-32-characters"  # noqa: S105


def _config(providers: dict[str, dict[str, str]]) -> AuthConfig:
    return AuthConfig(
        secret_key=SECRET,
        token=JWTConfig(secret_key=SECRET),
        oauth2_providers=providers,
    )


def _composed(providers: dict[str, dict[str, str]]) -> list[str]:
    bundle = AuthBundleProvider(config=_config(providers))
    bundle._compose_sub_providers()
    return [provider.name for provider in bundle._sub_providers]


def test_non_google_row_composes_the_generic_oauth2_provider() -> None:
    names = _composed({"github": {"client_id": "gh-client", "scope": "read:user"}})
    assert "oauth2" in names, (
        "a configured GitHub row must produce an OAuth2 integration; without it "
        "the config is silently inert"
    )
    # Google's dedicated provider is unrelated and must not appear for it.
    assert "google_oauth" not in names


def test_google_keeps_its_dedicated_provider_and_does_not_duplicate() -> None:
    names = _composed({"google": {"client_id": "g-client"}})
    assert "google_oauth" in names
    assert "oauth2" not in names, (
        "google is served by its dedicated provider; adding the generic one as "
        "well would register the same provider name twice"
    )


def test_google_and_another_provider_both_compose() -> None:
    names = _composed(
        {
            "google": {"client_id": "g-client"},
            "discord": {"client_id": "d-client"},
        }
    )
    assert "google_oauth" in names
    assert "oauth2" in names


def test_empty_placeholder_configures_nothing() -> None:
    # The canvas ships disabled rows with an empty client_id as placeholders.
    names = _composed({"google": {"client_id": ""}})
    assert "google_oauth" not in names
    assert "oauth2" not in names


def test_generic_provider_receives_only_the_non_google_rows() -> None:
    bundle = AuthBundleProvider(
        config=_config(
            {
                "google": {"client_id": "g-client"},
                "github": {"client_id": "gh"},
                "discord": {"client_id": "dc"},
            }
        )
    )
    bundle._compose_sub_providers()
    generic = next(p for p in bundle._sub_providers if isinstance(p, OAuth2Provider))
    assert set(generic.oauth2_providers) == {"github", "discord"}


@pytest.mark.asyncio
async def test_generic_provider_registers_each_configured_provider() -> None:
    """The composed provider must actually register, not only appear in a list."""
    from quadkit.auth.authn.oauth2 import OAuth2Manager
    from quadkit.di.container import Container

    bundle = AuthBundleProvider(
        config=_config({"github": {"client_id": "gh", "scope": "read:user"}})
    )
    bundle._compose_sub_providers()
    generic = next(p for p in bundle._sub_providers if isinstance(p, OAuth2Provider))
    container = Container()
    await generic.register(container)
    assert container.has(OAuth2Manager)
