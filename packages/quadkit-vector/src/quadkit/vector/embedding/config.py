"""Configuration for the OpenAI-compatible embedding client."""

from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar, Literal, cast

from quadkit.config.base import BaseConfig
from quadkit.validation import ConfigDict, Field, SecretStr

ENV_PREFIX: str = "QK_VECTOR__EMBEDDING__"


@dataclass(init=False)
class EmbeddingClientConfig(BaseConfig):
    """Configuration for the OpenAI-compatible embedding HTTP client.

    Reads from ``QK_VECTOR__EMBEDDING__*`` environment variables.
    Supports any backend that implements the OpenAI ``/v1/embeddings`` API:
    text-embeddings-inference (local), LM Studio, OpenAI, Cohere, FastEmbed, etc.

    Example::

        # Local FastEmbed (uses "texts" field):
        QK_VECTOR__EMBEDDING__API_BASE=http://fastembed:8000
        QK_VECTOR__EMBEDDING__MODEL=BAAI/bge-small-en-v1.5
        QK_VECTOR__EMBEDDING__DIMENSION=384
        QK_VECTOR__EMBEDDING__FORMAT=fastembed

        # Local (docker-compose, infinity embedding server):
        QK_VECTOR__EMBEDDING__API_BASE=http://fastembed
        QK_VECTOR__EMBEDDING__MODEL=nomic-ai/nomic-embed-text-v1.5
        QK_VECTOR__EMBEDDING__DIMENSION=768

        # Production (OpenAI — uses /v1/embeddings):
        QK_VECTOR__EMBEDDING__API_BASE=https://api.openai.com/v1
        QK_VECTOR__EMBEDDING__MODEL=text-embedding-3-small
        QK_VECTOR__EMBEDDING__DIMENSION=1536
        QK_VECTOR__EMBEDDING__API_KEY=sk-...
        QK_VECTOR__EMBEDDING__FORMAT=openai
    """

    model_config: ClassVar[ConfigDict] = cast(
        "ConfigDict",
        {
            "env_prefix": ENV_PREFIX,
            "env_nested_delimiter": "__",
            "extra": "ignore",
        },
    )

    api_base: str = Field(
        default="http://fastembed",
        description="Base URL of the embedding API. The client appends '/embeddings' to this URL.",
    )
    model: str = Field(
        default="nomic-ai/nomic-embed-text-v1.5",
        description="Embedding model identifier passed to the API.",
    )
    dimension: int = Field(
        default=768,
        description=(
            "Expected output vector dimension. Must match the model "
            "(768 for nomic-embed-text-v1.5, 1536 for text-embedding-ada-002)."
        ),
    )
    timeout: float = Field(
        default=30.0,
        description="HTTP request timeout in seconds.",
    )
    batch_size: int = Field(
        default=64,
        description="Maximum number of texts per embedding API request.",
    )
    api_key: SecretStr | None = Field(
        default=None,
        description="API key sent as Bearer token (required for OpenAI and most cloud providers).",
    )
    verify_tls: bool = Field(
        default=True,
        description=(
            "Verify the embedding endpoint's TLS certificate. "
            "Disable only for local plain-HTTP endpoints or test doubles."
        ),
    )
    format: Literal["openai", "fastembed", "cohere"] = Field(
        default="openai",
        description=(
            "API payload format. 'openai' uses {'input': [...]}, "
            "'fastembed' uses {'texts': [...]}, 'cohere' uses {'texts': [...]}."
        ),
    )


__all__ = ["EmbeddingClientConfig"]
