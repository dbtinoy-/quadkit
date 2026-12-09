"""Configuration schemas for Quadkit Intelligence.

This module defines Pydantic models for configuring LLM providers,
vector stores, and ML components.

Example:
    from quadkit.ai.config import AIConfig

    # From YAML
    config = AIConfig.from_yaml("application.yaml")

    # From environment
    config = AIConfig()  # reads QK_AI__* env vars
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, ClassVar
from urllib.parse import urlparse

from quadkit.ai import constants as const
from quadkit.config import BaseConfig
from quadkit.contracts.core.config import Environment
from quadkit.contracts.core.provider import ProviderProtocol
from quadkit.validation import ConfigDict, Field, field_validator, model_validator

# -- Environment Variable Prefixes -------------------------------------------

ENV_PREFIX: str = const.ENV_PREFIX
ENV_NESTED_DELIMITER: str = const.ENV_NESTED_DELIMITER


@dataclass
class _DisabledSubsystem:
    """Sentinel config returned when an optional AI sub-package is not installed."""

    enabled: bool = False

    def __bool__(self) -> bool:
        return False

    def __getattr__(self, name: str) -> None:
        return None


# These are optional runtime re-exports. Assign through distinct aliases so
# static analysis can type the optional fallback without redefining imports.
ClientConfig: Any
VectorConfig: Any
RAGConfig: Any
GovernanceConfig: Any
ObservabilityConfig: Any

try:
    from quadkit.ai.llm.config import ClientConfig as _ClientConfig
except ImportError:
    ClientConfig = None
else:
    ClientConfig = _ClientConfig

try:
    from quadkit.vector.config import VectorConfig as _VectorConfig
except ImportError:
    VectorConfig = None
else:
    VectorConfig = _VectorConfig

try:
    from quadkit.ai.rag.config import RAGConfig as _RAGConfig
except ImportError:
    RAGConfig = None
else:
    RAGConfig = _RAGConfig

try:
    from quadkit.ai.governance.config import GovernanceConfig as _GovernanceConfig
except ImportError:
    GovernanceConfig = None
else:
    GovernanceConfig = _GovernanceConfig

try:
    # The public projection can omit the optional observability package.
    from importlib import import_module as _import_module

    ObservabilityConfig = _import_module(
        "the optional provider module"
    ).ObservabilityConfig
except ImportError:
    ObservabilityConfig = None

#: Maps each mapping-valued subsystem field to the config model that owns it.
#: A field whose package is not installed maps to ``None``: the raw mapping is
#: left alone rather than guessed at, so a partially installed AI family still
#: loads the rest of its configuration.
_SUBSYSTEM_MODELS: dict[str, Any] = {
    "llm": ClientConfig,
    "vector": VectorConfig,
    "rag": RAGConfig,
}


class AIConfig(BaseConfig):
    """Complete configuration for Quadkit Intelligence.

    Attributes:
        name: Configuration name (default: "ai")
        enabled: Whether AI features are enabled
        llm: LLM configuration
        vector: Vector store configuration
        rag: RAG pipeline configuration
        governance: AI governance configuration
        observability: Observability configuration
        subsystems: Dynamic configuration for third-party AI subsystems
    """

    config_section: ClassVar[str] = "ai"

    model_config: ClassVar[ConfigDict] = ConfigDict(  # type: ignore[typeddict-unknown-key]  # pydantic-settings key on BaseConfig
        env_prefix=ENV_PREFIX,
        env_nested_delimiter=ENV_NESTED_DELIMITER,
        extra="ignore",
        arbitrary_types_allowed=True,
    )

    name: str = Field(default="ai", description="Configuration name")
    enabled: bool = Field(default=True, description="Enable AI features")
    env: Environment | None = Field(None, description="Deployment environment")
    llm: Any | None = Field(
        default=None,
        description="LLM configuration (optional)",
    )
    # Vector configuration is optional - avoid requiring a default provider
    # that pulls in external dependencies (e.g., Chroma) during simple test runs.
    vector: Any | None = Field(
        default=None,
        description="Vector store configuration",
    )
    rag: Any | None = Field(
        default=None,
        description="RAG pipeline configuration (optional)",
    )
    governance: Any = Field(
        default_factory=lambda: (
            GovernanceConfig() if GovernanceConfig is not None else _DisabledSubsystem()
        ),
        description="AI governance configuration",
    )
    observability: Any = Field(
        default_factory=lambda: (
            ObservabilityConfig()
            if ObservabilityConfig is not None
            else _DisabledSubsystem()
        ),
        description="AI observability configuration (tracing and metrics)",
    )
    subsystems: dict[str, dict[str, Any]] = Field(
        default_factory=dict,
        description=(
            "Dynamic configuration for third-party AI subsystems discovered "
            "via entry points.  Keys are subsystem names; values are their "
            "configuration dictionaries."
        ),
    )

    @classmethod
    def get_provider_class(cls) -> type[ProviderProtocol]:
        """Return the provider class for this config."""
        from quadkit.ai import AIProvider

        return AIProvider

    @field_validator("llm", "vector", "rag")
    @classmethod
    def _coerce_subsystem_configs(cls, value: Any, info: Any = None) -> Any:
        """Build the typed sub-config from the mapping a YAML/env loader gives.

        The documented shape (``ai.llm.provider: openai``) arrives here as a
        plain dict, and the provider layer expects a ``ClientConfig``-like
        object. Without this coercion the dict travelled in untyped and the
        first attribute read crashed — in every environment, before any
        security check could run. An already-typed value (or the
        ``_DisabledSubsystem`` sentinel) is passed through untouched, so
        callers may still construct the sub-config themselves.
        """
        if not isinstance(value, dict):
            return value
        model = _SUBSYSTEM_MODELS.get(getattr(info, "field_name", "") or "")
        return model.from_dict(value) if model is not None else value

    @model_validator(mode="after")
    def validate_production_security(self) -> AIConfig:
        """Block insecure AI configurations in production."""
        if self.environment == Environment.PRODUCTION:
            if self.llm and self.llm.api_key:
                key_value = self.llm.api_key.get_secret_value()
                if _is_insecure_key(key_value):
                    raise ValueError(
                        "CRITICAL SECURITY ERROR: Insecure LLM API key detected in PRODUCTION.\n"
                        "You MUST set a valid API key via QK_AI_LLM__API_KEY.",
                    )
            if self.llm and getattr(self.llm, "api_base", None):
                # A plaintext provider endpoint sends the API key and every
                # prompt over the wire in the clear. Operators point
                # ``api_base`` at self-hosted gateways routinely, so this is a
                # realistic misconfiguration rather than a theoretical one.
                scheme = urlparse(str(self.llm.api_base)).scheme.lower()
                if scheme not in ("https", ""):
                    raise ValueError(
                        "CRITICAL SECURITY ERROR: Insecure LLM api_base in "
                        f"PRODUCTION ({scheme}://).\n"
                        "Provider endpoints must use https; set "
                        "QK_AI_LLM__API_BASE to an https URL.",
                    )
        return self


#: Values that mean "nobody set a real key". Matched case-insensitively against
#: the whole key: a placeholder that *contains* one of these is still a
#: placeholder, and ``sk-...`` in particular is what the docs show.
_INSECURE_KEY_MARKERS: tuple[str, ...] = (
    "sk-...",
    "sk-test",
    "sk-placeholder",
    "change-me",
    "changeme",
    "your-api-key",
    "example",
    "dummy",
    "xxx",
)


def _is_insecure_key(value: str) -> bool:
    """Return whether *value* is a placeholder rather than a real secret."""
    lowered = value.strip().lower()
    if not lowered:
        return True
    return any(marker in lowered for marker in _INSECURE_KEY_MARKERS)


def get_subsystem_config(
    ai_config: AIConfig,
    subsystem_name: str,
    default: Any = None,
) -> Any:
    """Get configuration for a dynamically discovered AI subsystem.

    First checks the known top-level fields (``llm``, ``vector``, ``rag``,
    ``governance``, ``observability``).  Falls back to the ``subsystems``
    dict for third-party subsystems registered via entry points.

    Args:
        ai_config: The root AI configuration.
        subsystem_name: Name of the subsystem (e.g. ``"llm"``, ``"fine_tuning"``).
        default: Value returned when the subsystem has no configuration.

    Returns:
        The subsystem's configuration object or dict, or *default*.
    """
    # Built-in subsystems are explicit fields
    if hasattr(ai_config, subsystem_name):
        value = getattr(ai_config, subsystem_name)
        if value is not None:
            return value
    # Dynamic subsystems live in the subsystems dict
    return ai_config.subsystems.get(subsystem_name, default)


ContextOptimizationConfig: Any
DocumentFormat: Any
IngestionConfig: Any
PipelineConfig: Any
PipelineStageType: Any
PostProcessingConfig: Any
QualityAssuranceConfig: Any
QueryProcessingConfig: Any
RetrievalConfig: Any
RoutingStrategyType: Any
SynthesisConfig: Any

try:
    # Resolve the group together: a missing module or member disables it all.
    import quadkit.ai.rag.config as _rag_config

    ContextOptimizationConfig = _rag_config.ContextOptimizationConfig
    DocumentFormat = _rag_config.DocumentFormat
    IngestionConfig = _rag_config.IngestionConfig
    PipelineConfig = _rag_config.PipelineConfig
    PipelineStageType = _rag_config.PipelineStageType
    PostProcessingConfig = _rag_config.PostProcessingConfig
    QualityAssuranceConfig = _rag_config.QualityAssuranceConfig
    QueryProcessingConfig = _rag_config.QueryProcessingConfig
    RetrievalConfig = _rag_config.RetrievalConfig
    RoutingStrategyType = _rag_config.RoutingStrategyType
    SynthesisConfig = _rag_config.SynthesisConfig
except (ImportError, AttributeError):
    ContextOptimizationConfig = None
    DocumentFormat = None
    IngestionConfig = None
    PipelineConfig = None
    PipelineStageType = None
    PostProcessingConfig = None
    QualityAssuranceConfig = None
    QueryProcessingConfig = None
    RetrievalConfig = None
    RoutingStrategyType = None
    SynthesisConfig = None


__all__ = [
    "ENV_NESTED_DELIMITER",
    "ENV_PREFIX",
    "AIConfig",
    "get_subsystem_config",
]
