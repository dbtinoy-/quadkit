"""The AI production guard must run on the shape operators actually write.

``AIConfig.llm``/``vector``/``rag`` were typed ``Any``, so the mapping that a
YAML file or ``QK_AI__LLM__*`` environment produces travelled in untyped and
the provider layer crashed on the first attribute read. Two failures hid
behind that:

* the documented YAML shape could not boot at all, and
* the production security validator could never run on it, so the guard that
  exists to refuse an insecure key in production was unreachable.

These tests pin the shape, the coercion, and the boot-level refusal.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from quadkit.ai.config import AIConfig
from quadkit.app.config_validation import (
    _RejectedSection,
    _section_configs,
    validate_app_config,
)
from quadkit.config import QuadkitConfig
from quadkit.contracts.core.config import Environment
from quadkit.contracts.exceptions.config import ConfigurationError

#: The shape CONFIGURATION.md tells operators to write.
DOCUMENTED_LLM = {
    "provider": "openai",
    "model": "gpt-4o",
    "api_key": "sk-live-abcdef123456",
    "temperature": 0.7,
    "timeout": 60,
}


class TestMappingCoercion:
    """A mapping section becomes the typed config the provider expects."""

    def test_llm_mapping_becomes_client_config(self) -> None:
        """The documented YAML shape yields a real client config."""
        config = AIConfig.from_dict({"llm": DOCUMENTED_LLM})

        # The provider reads attributes, not keys.
        assert config.llm.provider is not None
        assert config.llm.model == "gpt-4o"
        assert config.llm.api_key.get_secret_value() == "sk-live-abcdef123456"

    def test_vector_and_rag_mappings_are_coerced(self) -> None:
        """All three mapping fields take the same path."""
        config = AIConfig.from_dict(
            {"vector": {"backend": "memory"}, "rag": {"chunk_size": 256}}
        )

        assert not isinstance(config.vector, dict)
        assert not isinstance(config.rag, dict)

    def test_an_already_typed_config_is_untouched(self) -> None:
        """Callers that build the sub-config themselves keep their object."""
        from quadkit.ai.llm.config import ClientConfig

        built = ClientConfig(provider="openai", model="gpt-4o")
        config = AIConfig(llm=built)

        assert config.llm is built

    def test_a_missing_optional_package_leaves_the_mapping_alone(self) -> None:
        """No model means no guess: the raw mapping survives the load."""
        import quadkit.ai.config as ai_config

        original = ai_config._SUBSYSTEM_MODELS["llm"]
        ai_config._SUBSYSTEM_MODELS["llm"] = None
        try:
            config = AIConfig.from_dict({"llm": {"model": "unknown-provider"}})
            assert config.llm == {"model": "unknown-provider"}
        finally:
            ai_config._SUBSYSTEM_MODELS["llm"] = original


class TestProductionGuard:
    """An insecure key is refused in production and tolerated elsewhere."""

    def test_insecure_key_is_refused_in_production(self) -> None:
        """The guard fires on the documented mapping shape."""
        with pytest.raises(ValueError, match="CRITICAL SECURITY ERROR"):
            AIConfig.from_dict({"env": "production", "llm": {"api_key": "sk-test"}})

    def test_secure_key_is_allowed_in_production(self) -> None:
        """A real key boots."""
        config = AIConfig.from_dict({"env": "production", "llm": DOCUMENTED_LLM})
        assert config.environment is Environment.PRODUCTION

    def test_insecure_key_is_tolerated_in_development(self) -> None:
        """The guard is a production control, not a blanket ban."""
        config = AIConfig.from_dict({"env": "development", "llm": {"api_key": "sk-test"}})
        assert config.llm.api_key.get_secret_value() == "sk-test"


class TestSectionEnvironment:
    """Boot validation must judge a section against the deployment's env.

    The environment was stamped onto the section *after* construction, so a
    config's ``@model_validator`` — which runs during construction — evaluated
    every production rule against the development default and passed.
    """

    def test_section_receives_the_root_environment_at_construction(self) -> None:
        """The materialized section reports the root's environment."""
        root = QuadkitConfig.from_dict({"env": "production", "ai": {}})
        sections = _section_configs(root, MagicMock())

        ai_sections = [s for s in sections if isinstance(s, AIConfig)]
        assert ai_sections, "the ai section was not materialized"
        assert ai_sections[0].environment is Environment.PRODUCTION

    def test_a_section_that_rejects_its_config_fails_the_boot(self) -> None:
        """A constructor verdict is a refusal, not a silent skip."""
        root = QuadkitConfig.from_dict(
            {"env": "production", "ai": {"llm": {"api_key": "sk-test"}}}
        )

        with pytest.raises(ConfigurationError, match="refusing to start"):
            validate_app_config(root, MagicMock())

    def test_the_rejected_section_names_itself(self) -> None:
        """The issue points at the section an operator has to fix."""
        root = QuadkitConfig.from_dict(
            {"env": "production", "ai": {"llm": {"api_key": "sk-test"}}}
        )
        sections = _section_configs(root, MagicMock())

        rejected = [s for s in sections if isinstance(s, _RejectedSection)]
        assert rejected, "the refused section was dropped instead of reported"
        assert rejected[0].section == "ai"
        (issue,) = rejected[0].validate_for_environment()
        assert issue.severity == "error"
        assert issue.field == "ai"

    def test_development_still_tolerates_the_same_config(self) -> None:
        """The same section is fine outside production."""
        root = QuadkitConfig.from_dict(
            {"env": "development", "ai": {"llm": {"api_key": "sk-test"}}}
        )
        validate_app_config(root, MagicMock())


class TestExpandedProductionChecks:
    """The guard covers the transport, not just the key string.

    A placeholder key was the only thing checked before. An ``http://``
    provider endpoint leaks the key and every prompt, and operators point
    ``api_base`` at self-hosted gateways routinely.
    """

    def test_plaintext_api_base_is_refused_in_production(self) -> None:
        """Cleartext transport to the provider is a production failure."""
        with pytest.raises(ValueError, match="Insecure LLM api_base"):
            AIConfig.from_dict(
                {
                    "env": "production",
                    "llm": {
                        "api_key": "sk-live-abcdef123456",
                        "api_base": "http://gateway.internal/v1",
                    },
                }
            )

    def test_https_api_base_is_allowed(self) -> None:
        """The secure form boots."""
        config = AIConfig.from_dict(
            {
                "env": "production",
                "llm": {
                    "api_key": "sk-live-abcdef123456",
                    "api_base": "https://api.openai.com/v1",
                },
            }
        )
        assert str(config.llm.api_base) == "https://api.openai.com/v1"

    def test_a_self_hosted_https_gateway_is_allowed(self) -> None:
        """Self-hosting is legitimate as long as the transport is TLS."""
        config = AIConfig.from_dict(
            {
                "env": "production",
                "llm": {
                    "api_key": "sk-live-abcdef123456",
                    "api_base": "https://llm-gateway.internal/v1",
                },
            }
        )
        assert config.llm is not None

    @pytest.mark.parametrize(
        "placeholder",
        ["sk-...", "sk-test", "change-me", "changeme", "your-api-key", "dummy-token"],
    )
    def test_common_placeholders_are_refused(self, placeholder: str) -> None:
        """Every documented placeholder fails closed, not just the first one."""
        with pytest.raises(ValueError, match="CRITICAL SECURITY ERROR"):
            AIConfig.from_dict(
                {"env": "production", "llm": {"api_key": placeholder}}
            )

    def test_a_real_looking_key_passes(self) -> None:
        """The check must not reject keys for merely containing letters."""
        config = AIConfig.from_dict(
            {"env": "production", "llm": {"api_key": "sk-proj-Xk29fQzmA7bT3nLp"}}
        )
        assert config.llm is not None
