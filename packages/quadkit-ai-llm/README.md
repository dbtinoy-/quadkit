# quadkit-ai-llm

LLM client layer for the Quadkit Framework — OpenAI, Anthropic, Ollama, Cohere, Groq, Mistral

---

## Overview

LLM client layer for the Quadkit Framework. Provides typed, async-first clients for 15 providers, multi-provider routing, thinking/reasoning control, structured extraction, streaming, embeddings, and model management — all wired through the DI container via `LLMModule`. `configure()` with no arguments uses defaults and initializes the default client during application boot. Booting never requires an API key — it is only needed when the first request is made; `stub()` is the test-safe path.


> Full documentation: [docs.quadkit.dev](https://docs.quadkit.dev)
## Install

```bash
uv add quadkit-ai-llm
# Optional extras
uv add "quadkit-ai-llm[openai,anthropic,ollama]"
```

| Extra | Contents |
| --- | --- |
| `[openai]` / `[anthropic]` / `[ollama]` / `[groq]` / `[mistral]` / `[cohere]` / `[huggingface]` | provider SDKs |
| `[cache]` | `redis` — response caching |
| `[prompts]` | `jinja2` — prompt templates |
| `[structured]` | `instructor` — structured outputs |
| `[admin]` | `the optional provider` — LLM admin panels |
| `[all]` | every provider extra above |
| `[dev]` / `[test]` | tooling bundles |

## Quick Start

```python
from quadkit import Application
from quadkit.di.module import Module, module

from quadkit.ai.llm import LLMModule
from quadkit.ai.llm.config import ClientConfig


@module(
    imports=[
        LLMModule.configure(
            ClientConfig(provider="anthropic", model="claude-sonnet-4-6")
        )
    ]
)
class AppModule(Module):
    pass


async with Application.boot(modules=[AppModule]) as app:
    # use app.container to resolve services
    ...
```

## Configuration

> **Zero-config usage:** `LLMModule.configure()` with no arguments uses default settings (provider `openai`, model `gpt-4-turbo`). Booting never requires an API key — the key (via config or the provider SDK env var) is only needed when the first request is made, and a missing SDK skips client registration with a warning instead of failing boot. For tests, use `LLMModule.stub()`.

### Option 1 — YAML file

```yaml
# application.yaml
ai_llm:
  provider: "anthropic"
  model: "claude-sonnet-4-6"
  api_key: "${QK_AI_LLM__API_KEY}"
  temperature: 0.7
  max_tokens: null
```

### Option 2 — Profiles + Environment Variables *(recommended)*

```bash
export QK_AI_LLM__PROVIDER=anthropic
# Environment variables for each field
```

### Option 3 — Python

```python
from quadkit.ai.llm.config import ClientConfig
from quadkit.ai.llm import LLMModule

config = ClientConfig(
    provider="anthropic",
    model="claude-sonnet-4-6",
)
LLMModule.configure(config)
```

### Config reference

| Field | Default | Env var | Description |
|-------|---------|---------|-------------|
| `enabled` | `True` | `QK_AI_LLM__ENABLED` | Enable the LLM subsystem |
| `provider` | `openai` | `QK_AI_LLM__PROVIDER` | LLM provider |
| `model` | `gpt-4-turbo` | `QK_AI_LLM__MODEL` | Model name |
| `api_key` | `None` | `QK_AI_LLM__API_KEY` | Provider API key |
| `api_base` | `None` | `QK_AI_LLM__API_BASE` | Custom endpoint (Azure, local, proxy) |
| `temperature` | `0.7` | `QK_AI_LLM__TEMPERATURE` | Sampling temperature (0.0–2.0) |
| `max_tokens` | `None` | `QK_AI_LLM__MAX_TOKENS` | Response token limit |
| `timeout` | `60.0` | `QK_AI_LLM__TIMEOUT` | Request timeout in seconds |
| `enable_cache` | `False` | `QK_AI_LLM__ENABLE_CACHE` | Cache responses |
| `cache_ttl` | `3600` | `QK_AI_LLM__CACHE_TTL` | Cache TTL in seconds |
| `thinking` | `None` | — | Reasoning/thinking control configuration |

## Module Factory Methods

| Method | Description |
|--------|-------------|
| `LLMModule.configure(config)` | Single-provider client |
| `LLMModule.configure(routing=LLMConfig())` | Multi-provider routing cascade |
| `LLMModule.stub()` | No-op client for tests |

## Canonical surface

122 root names in six groups — everything else is reachable from the owning
submodule. Depend on the group that matches your job:

| Group | Representative names |
| --- | --- |
| Clients | `OpenAIClient`, `AnthropicClient`, `OllamaClient`, `GroqClient`, `MistralClient`, `CohereClient`, `OpenRouterClient`, `SecureLLMClient`, `ProviderRegistry` (`AbstractLLMClient` and the rest live in `clients/`) |
| Token counting | `create_token_counter`, `TiktokenCounter`, `CharEstimateCounter`, `TokenCount`, `TokenUsage` |
| Structured output | `complete_with_json`, `complete_with_schema`, `PydanticOutputParser`, `JSONExtractor`, `InstructorExtractor` |
| Pricing / routing | `PricingCostEstimator`, `CostEstimate`, `ModelSelector`, `create_cost_optimized_selector`, `enforce_pin_policy` |
| Prompt security | `SecurePromptTemplate`, `create_assistant_template`, `create_data_extraction_template` |
| Observability | `LLMRequestSentHook`, `LLMResponseReceivedHook`, `MetricsCollector`, `LLMCache` / `RedisLLMCache` |

Errors (`LLMError` and siblings) and config (`LLMConfig`, `ClientConfig`,
provider configs) round out the root. Observe completions through the hooks
and metrics — no `EventBus` domain events ship (the never-published
`LLMCompletionEvent` was removed in Wave 4).

## Key Features

- **15 providers**: OpenAI, Anthropic, Google Gemini, Azure OpenAI, AWS Bedrock, Google Vertex AI, Ollama, Groq, Mistral, Cohere, DeepSeek, Fireworks, Together, Cloudflare Workers, OpenRouter
- **Multi-provider routing**: Sequential, cost-optimized, and latency-optimized strategies
- **Thinking/reasoning control**: Extended thinking with token budget and suppression
- **Structured extraction**: JSON schema and Pydantic model extraction
- **Streaming**: Async streaming response support
- **Embeddings**: Text embedding client with same provider
- **Caching**: Response-level caching with configurable TTL

## Testing

```python
async with Application.boot(modules=[LLMModule.stub()]) as app:
    # your test code
    ...
```

## Security

- **Secret handling:** supply provider API keys via secret/config injection; never hardcode credentials.
- **Error redaction:** provider-controlled exception messages/details/chains are sanitized by `sanitize_llm_error` before crossing package boundaries. Regression: `tests/unit/test_exception_redaction.py`.
- **Audit/logging:** `LLMAuditBridge` emits metadata only (provider/model/tokens/request/prompt hash) - no raw prompts/completions/credentials.
- **Prompt/response sensitivity:** treat prompts, completions, logs, traces, and error payloads as sensitive data.

Use least-privilege provider keys and review log sink access, redaction and
retention. Provider/model selection and fallback behavior require deployment
validation; do not assume arbitrary downstream logs are sanitized.

## Key Source Files

| File | What it contains |
|------|-----------------|
| `src/quadkit/ai/llm/module.py` | `LLMModule.configure()` and `LLMModule.stub()` |
| `src/quadkit/ai/llm/config.py` | `ClientConfig` |
| `src/quadkit/ai/llm/routing/config.py` | `LLMConfig`, `ProviderConfig` for routing |
| `src/quadkit/ai/llm/di/provider.py` | `LLMProvider` — registers and boots the client |
| `src/quadkit/ai/llm/clients/` | Provider implementations |
| `src/quadkit/ai/llm/thinking/` | `ThinkingConfig` handling and suppression |
| `src/quadkit/ai/llm/exceptions.py` | Full exception hierarchy |
