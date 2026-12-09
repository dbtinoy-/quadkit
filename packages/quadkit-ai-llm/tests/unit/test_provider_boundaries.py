"""Provider-boundary contracts: extras, error redaction, boot safety, wrappers.

Every provider client maps SDK/transport failures to fixed, secret-free
messages; every optional SDK is installed by a documented extra whose name
appears in the ``ImportError``; constructing or registering a client never
requires an API key (keys are needed at call time, not boot time); and the
cache/enrichment wrappers preserve the client protocol shape.
"""

from __future__ import annotations

import sys
from typing import Any
from unittest.mock import MagicMock

import pytest

from quadkit.ai.llm.clients.anthropic import AnthropicClient
from quadkit.ai.llm.clients.aws_bedrock import BedrockClient
from quadkit.ai.llm.clients.cloudflare_workers import CloudflareWorkersClient
from quadkit.ai.llm.clients.cohere import CohereClient
from quadkit.ai.llm.clients.gemini import GeminiClient
from quadkit.ai.llm.clients.groq import GroqClient
from quadkit.ai.llm.clients.mistral import MistralClient
from quadkit.ai.llm.clients.ollama import OllamaClient
from quadkit.ai.llm.clients.openai import OpenAIClient
from quadkit.ai.llm.clients.openrouter import OpenRouterClient
from quadkit.ai.llm.clients.vertex_ai import VertexAIClient
from quadkit.ai.llm.config import ClientConfig
from quadkit.ai.llm.embedding.config import LocalEmbeddingConfig
from quadkit.ai.llm.embedding.local import LocalEmbeddingAdapter
from quadkit.ai.llm.exceptions import (
    LLMAuthenticationError,
    LLMError,
)
from quadkit.ai.llm.types import AIError, ChatMessage, Completion
from quadkit.ai.llm.wrappers import CompletionEnricher, LLMCacheWrapper
from quadkit.contracts.web.http_models import HttpStatusError
from quadkit.result import Err, Ok

SECRET = "sk-live-should-never-leak-7f3a9c"


def _block(monkeypatch: pytest.MonkeyPatch, *names: str) -> None:
    """Make the named modules unimportable (missing-extra simulation)."""
    for name in names:
        monkeypatch.setitem(sys.modules, name, None)


def _unconstructed(client_cls: type) -> Any:
    """Return a client instance without running ``__init__`` (no SDK needed).

    Error mappers are pure functions of the caught exception; they must not
    depend on client state, so exercising them without construction also pins
    that decoupling.
    """
    return object.__new__(client_cls)


def _aiohttp_error(status: int, message: str) -> Exception:
    import aiohttp
    from multidict import CIMultiDict
    from yarl import URL

    request_info = aiohttp.RequestInfo(URL("https://provider.invalid/v1"), "POST", CIMultiDict())
    return aiohttp.ClientResponseError(
        request_info, (), status=status, message=message
    )


def _http_status_error(status: int, message: str) -> HttpStatusError:
    err = MagicMock(spec=HttpStatusError)
    err.status = status
    err.__str__.return_value = message
    return err


def _assert_no_leak(rendered: str) -> None:
    assert SECRET not in rendered
    assert "sk-live" not in rendered


class TestExtraErrorMessages:
    """Missing SDKs fail with the documented ``quadkit-ai-llm[<extra>]`` pointer."""

    def test_bedrock_names_bedrock_extra(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _block(monkeypatch, "boto3")
        config = ClientConfig(provider="aws-bedrock", extra={"aws_region": "us-east-1"})
        with pytest.raises(ImportError, match=r"quadkit-ai-llm\[bedrock\]"):
            BedrockClient(config)

    def test_vertex_names_vertex_extra(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _block(monkeypatch, "google.auth", "google.auth.transport.requests")
        config = ClientConfig(provider="google-vertex", extra={"vertex_project": "p"})
        with pytest.raises(ImportError, match=r"quadkit-ai-llm\[vertex\]"):
            VertexAIClient(config)

    def test_local_embedding_names_local_extra(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _block(monkeypatch, "sentence_transformers")
        adapter = LocalEmbeddingAdapter(LocalEmbeddingConfig())
        with pytest.raises(Exception, match=r"quadkit-ai-llm\[local\]"):
            adapter._load_model()

    def test_openai_names_openai_extra(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _block(monkeypatch, "openai")
        with pytest.raises(ImportError, match=r"quadkit-ai-llm\[openai\]"):
            OpenAIClient(ClientConfig(provider="openai"))

    def test_anthropic_names_anthropic_extra(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _block(monkeypatch, "anthropic")
        with pytest.raises(ImportError, match=r"quadkit-ai-llm\[anthropic\]"):
            AnthropicClient(ClientConfig(provider="anthropic"))

    def test_ollama_names_ollama_extra(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _block(monkeypatch, "ollama")
        with pytest.raises(ImportError, match=r"quadkit-ai-llm\[ollama\]"):
            OllamaClient(ClientConfig(provider="ollama"))


def _message_mappers() -> list[Any]:
    return [
        _unconstructed(OpenAIClient),
        _unconstructed(AnthropicClient),
    ]


def _aiohttp_status_mappers() -> list[Any]:
    return [
        _unconstructed(CohereClient),
        _unconstructed(GroqClient),
        _unconstructed(MistralClient),
        _unconstructed(OpenRouterClient),
    ]


def _http_status_mappers() -> list[Any]:
    return [
        _unconstructed(GeminiClient),
        _unconstructed(CloudflareWorkersClient),
        _unconstructed(VertexAIClient),
    ]


class TestProviderErrorRedaction:
    """No provider mapper propagates SDK/transport-controlled text."""

    @pytest.mark.parametrize("client", _message_mappers(), ids=["openai", "anthropic"])
    def test_message_mapper_redacts_generic_failure(self, client: Any) -> None:
        with pytest.raises(AIError) as exc_info:
            client._handle_error_as_result(RuntimeError(f"provider boom {SECRET}"))

        rendered = f"{exc_info.value} {exc_info.value.args!r}"
        _assert_no_leak(rendered)
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__suppress_context__ is True

    @pytest.mark.parametrize("client", _message_mappers(), ids=["openai", "anthropic"])
    def test_message_mapper_redacts_auth_failure(self, client: Any) -> None:
        with pytest.raises(LLMAuthenticationError) as exc_info:
            client._handle_error_as_result(
                RuntimeError(f"authentication failed for key {SECRET}")
            )

        _assert_no_leak(str(exc_info.value))
        assert exc_info.value.__cause__ is None

    @pytest.mark.parametrize(
        "client", _aiohttp_status_mappers(), ids=["cohere", "groq", "mistral", "openrouter"]
    )
    def test_status_mapper_redacts_transport_failure(self, client: Any) -> None:
        with pytest.raises(AIError) as exc_info:
            client._handle_error_as_result(_aiohttp_error(500, f"backend says {SECRET}"))

        _assert_no_leak(str(exc_info.value))
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__suppress_context__ is True

    @pytest.mark.parametrize(
        "client", _aiohttp_status_mappers(), ids=["cohere", "groq", "mistral", "openrouter"]
    )
    def test_status_mapper_redacts_auth_failure(self, client: Any) -> None:
        with pytest.raises(LLMAuthenticationError) as exc_info:
            client._handle_error_as_result(
                _aiohttp_error(401, f"invalid key {SECRET}")
            )

        _assert_no_leak(str(exc_info.value))
        assert exc_info.value.__cause__ is None

    @pytest.mark.parametrize(
        "client",
        _aiohttp_status_mappers(),
        ids=["cohere", "groq", "mistral", "openrouter"],
    )
    def test_status_mapper_rate_limit_is_fixed_text(self, client: Any) -> None:
        result = client._handle_error_as_result(
            _aiohttp_error(429, f"slow down {SECRET}")
        )

        assert result.is_err()
        _assert_no_leak(f"{result.unwrap_err()} {result.unwrap_err().details!r}")

    @pytest.mark.parametrize(
        "client", _http_status_mappers(), ids=["gemini", "cloudflare", "vertex"]
    )
    def test_http_status_mapper_redacts_auth_failure(self, client: Any) -> None:
        with pytest.raises(LLMAuthenticationError) as exc_info:
            client._handle_error_as_result(
                _http_status_error(401, f"bad credentials {SECRET}")
            )

        _assert_no_leak(str(exc_info.value))
        assert exc_info.value.__cause__ is None

    @pytest.mark.parametrize(
        "client", _http_status_mappers(), ids=["gemini", "cloudflare", "vertex"]
    )
    def test_http_status_mapper_redacts_generic_failure(self, client: Any) -> None:
        with pytest.raises(AIError) as exc_info:
            client._handle_error_as_result(
                _http_status_error(500, f"backend says {SECRET}")
            )

        _assert_no_leak(str(exc_info.value))
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__suppress_context__ is True

    def test_bedrock_mapper_redacts_generic_failure(self) -> None:
        from quadkit.ai.llm.clients._bedrock_errors import error_to_result

        with pytest.raises(AIError) as exc_info:
            error_to_result(RuntimeError(f"botocore boom {SECRET}"))

        _assert_no_leak(str(exc_info.value))
        assert exc_info.value.__cause__ is None

    def test_bedrock_mapper_redacts_auth_failure(self) -> None:
        from quadkit.ai.llm.clients._bedrock_errors import error_to_result

        class _Denied(Exception):
            response = {"Error": {"Code": "AccessDeniedException"}}

        with pytest.raises(LLMAuthenticationError) as exc_info:
            error_to_result(_Denied(f"denied {SECRET}"))

        _assert_no_leak(str(exc_info.value))
        assert exc_info.value.__cause__ is None


class TestBootWithoutKey:
    """Clients construct and register without credentials; keys bind at call time."""

    def test_openai_constructs_without_key(self) -> None:
        pytest.importorskip("openai")
        client = OpenAIClient(ClientConfig(provider="openai", model="gpt-4o"))
        assert client.config.api_key is None

    def test_gemini_defers_key_requirement_to_call_time(self) -> None:
        client = GeminiClient(ClientConfig(provider="gemini"))
        with pytest.raises(LLMAuthenticationError):
            client._api_key  # noqa: SLF001 — the test pins the lazy boundary

    async def test_register_skips_gracefully_when_sdk_missing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from unittest.mock import AsyncMock

        from quadkit.ai.llm.di import provider as provider_module
        from quadkit.ai.llm.di.provider import LLMProvider

        monkeypatch.setattr(
            provider_module,
            "create_llm_client",
            AsyncMock(side_effect=ImportError("No module named 'openai'")),
        )

        registrar = MagicMock()
        provider = LLMProvider(config=ClientConfig(provider="openai"))

        await provider.register(registrar)  # must not raise

        assert provider.llm_client is None

    async def test_stub_registers_without_any_sdk(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from quadkit.ai.llm.di.provider import LLMProvider
        from quadkit.ai.llm.module import LLMModule

        _block(monkeypatch, "openai", "anthropic", "ollama")
        module = LLMModule.stub()
        provider = next(
            p for p in module.providers if isinstance(p, LLMProvider)
        )

        await provider.register(MagicMock())

        assert provider.llm_client is not None


class _FakeCache:
    """Minimal in-memory ``LLMCacheProtocol``."""

    def __init__(self, fail_on_set: bool = False) -> None:
        self.store: dict[str, Any] = {}
        self.fail_on_set = fail_on_set

    async def get(self, key: str) -> Any | None:
        return self.store.get(key)

    async def set(self, key: str, value: Any, ttl: float | None = None) -> None:
        if self.fail_on_set:
            raise RuntimeError("cache backend down")
        self.store[key] = value


class _FakeClient:
    """Counting stand-in for an inner ``LLMClientProtocol``."""

    def __init__(self, completion: Completion | None = None) -> None:
        self.calls = 0
        self._completion = completion or Completion(content="hi", model="")

    async def complete(self, messages: Any, **kwargs: Any) -> Any:
        self.calls += 1
        return Ok(self._completion)

    def stream_chat(self, messages: Any, **kwargs: Any) -> Any:
        return "stream-passthrough"

    async def health_check(self, timeout: float = 5.0) -> Any:
        return "healthy"

    async def close(self) -> None:
        return None


def _messages() -> list[ChatMessage]:
    return [ChatMessage(role="user", content="hello")]


class TestCompletionEnricher:
    """Provenance back-fill fills gaps and never overwrites provider values."""

    async def test_backfills_missing_provenance(self) -> None:
        inner = _FakeClient(Completion(content="hi", model=""))
        wrapped = CompletionEnricher.wrap(
            inner, provider="openai", model="gpt-4o", model_revision="2024-01-01"
        )

        result = await wrapped.complete(_messages())

        completion = result.unwrap()
        assert completion.provider == "openai"
        assert completion.model == "gpt-4o"
        assert completion.model_revision == "2024-01-01"
        assert completion.prompt_hash is not None

    async def test_never_overwrites_populated_fields(self) -> None:
        inner = _FakeClient(
            Completion(
                content="hi",
                model="provider-model",
                provider="provider",
                model_revision="rev-9",
                prompt_hash=b"\x00" * 32,
            )
        )
        wrapped = CompletionEnricher.wrap(inner, provider="openai", model="gpt-4o")

        completion = (await wrapped.complete(_messages())).unwrap()

        assert completion.provider == "provider"
        assert completion.model == "provider-model"
        assert completion.model_revision == "rev-9"
        assert completion.prompt_hash == b"\x00" * 32

    async def test_prompt_hash_is_stable(self) -> None:
        wrapped = CompletionEnricher.wrap(
            _FakeClient(), provider="openai", model="gpt-4o"
        )

        first = (await wrapped.complete(_messages())).unwrap().prompt_hash
        second = (await wrapped.complete(_messages())).unwrap().prompt_hash

        assert first == second

    async def test_errors_pass_through_unenriched(self) -> None:
        class _Failing(_FakeClient):
            async def complete(self, messages: Any, **kwargs: Any) -> Any:
                return Err(LLMError("nope"))

        wrapped = CompletionEnricher.wrap(_Failing(), provider="openai", model="m")

        result = await wrapped.complete(_messages())

        assert result.is_err()
        assert isinstance(result.unwrap_err(), LLMError)

    async def test_passthrough_methods(self) -> None:
        wrapped = CompletionEnricher.wrap(_FakeClient(), provider="p", model="m")

        assert wrapped.stream_chat([]) == "stream-passthrough"
        assert await wrapped.health_check() == "healthy"
        assert await wrapped.close() is None


class TestLLMCacheWrapper:
    """Content-keyed caching short-circuits hits and isolates failures."""

    async def test_miss_calls_inner_and_populates_cache(self) -> None:
        inner = _FakeClient()
        wrapped = LLMCacheWrapper.wrap(inner, _FakeCache(), provider="p", model="m")

        result = await wrapped.complete(_messages())

        assert result.is_ok()
        assert inner.calls == 1

    async def test_hit_short_circuits_inner_client(self) -> None:
        inner = _FakeClient()
        cache = _FakeCache()
        wrapped = LLMCacheWrapper.wrap(inner, cache, provider="p", model="m")

        await wrapped.complete(_messages())
        result = await wrapped.complete(_messages())

        assert result.is_ok()
        assert inner.calls == 1

    async def test_kwargs_participate_in_cache_key(self) -> None:
        inner = _FakeClient()
        wrapped = LLMCacheWrapper.wrap(inner, _FakeCache(), provider="p", model="m")

        await wrapped.complete(_messages(), temperature=0.0)
        await wrapped.complete(_messages(), temperature=1.0)

        assert inner.calls == 2

    async def test_cache_set_failure_does_not_fail_completion(self) -> None:
        inner = _FakeClient()
        wrapped = LLMCacheWrapper.wrap(
            inner, _FakeCache(fail_on_set=True), provider="p", model="m"
        )

        result = await wrapped.complete(_messages())

        assert result.is_ok()

    async def test_bind_cache_late_binds_backend(self) -> None:
        inner = _FakeClient()
        wrapped = LLMCacheWrapper.wrap(inner, _FakeCache(), provider="p", model="m")
        late = _FakeCache()

        LLMCacheWrapper.bind_cache(wrapped, late)
        await wrapped.complete(_messages())
        await wrapped.complete(_messages())

        assert inner.calls == 1
        assert len(late.store) == 1

    def test_bind_cache_rejects_unwrapped_clients(self) -> None:
        with pytest.raises(TypeError, match="LLMCacheWrapper.wrap"):
            LLMCacheWrapper.bind_cache(_FakeClient(), _FakeCache())  # type: ignore[arg-type]

    async def test_streaming_is_passthrough(self) -> None:
        wrapped = LLMCacheWrapper.wrap(_FakeClient(), _FakeCache(), provider="p", model="m")

        assert wrapped.stream_chat([]) == "stream-passthrough"
        assert await wrapped.health_check() == "healthy"
        assert await wrapped.close() is None
