# Give AI a pattern to follow

*Agents, LLMs, RAG, Skills — contract-driven, container-assembled.*

[![PyPI version](https://img.shields.io/pypi/v/quadkit-ai?color=%2334D058&label=pypi%20package)](https://pypi.org/project/quadkit-ai/)
[![Python versions](https://img.shields.io/pypi/pyversions/quadkit-ai?color=%2334D058)](https://pypi.org/project/quadkit-ai/)
[![License](https://img.shields.io/pypi/l/quadkit-ai?color=%2334D058)](https://github.com/dbtinoy-/quadkit/blob/main/LICENSE)

`quadkit-ai` is the AI layer of the [quadkit framework](https://github.com/dbtinoy-/quadkit): a thin coordinator that wires the quadkit-ai family — agents, LLMs, RAG, memory, skills, MCP, session, workers, observability, feedback, guard, governance, evaluation, prompt, relay — into the container through entry-point discovery. one install, one `Application.boot`, and the whole family is resolvable by contract. every backend is swappable: run it on your own infra or point it at an API.

- **contract-driven.** agents, llms, rag, memory — one container, one boot call.
- **async, end to end.** the container, the modules, the controllers — concurrency-safe by construction.
- **contracts everywhere.** every package talks through protocols, so swapping an implementation never ripples.
- **local-first.** defaults point at any OpenAI-compatible server — Ollama, LM Studio, vLLM — hosted providers are a config change away.

→ full docs at [docs.quadkit.dev](https://docs.quadkit.dev)

## install

```bash
uv add "quadkit[ai,web]"    # framework + web + ai + server (what the example below uses)
uv add quadkit-ai           # just the coordinator
pip install "quadkit[ai,web]"
```

Coordinator extras (each pulls the matching subsystem): `[llm]`,
`[rag]`, `[vector]`, `[web]`, `[llm-utils]` (tokenizer/template/cache
helpers), `[docs]`, `[all]`, plus `[dev]` / `[test]` tooling.

## 60 seconds, end to end

```python
from quadkit import Application
from quadkit.web import Controller, get, WebModule
from quadkit.web.server import run_server
from quadkit.ai.llm import LLMModule, ClientConfig
from quadkit.contracts.ai import LLMClientProtocol, ChatMessage, Role


class ChatController(Controller):
    def __init__(self, llm: LLMClientProtocol):
        self.llm = llm

    @get("/chat")
    async def chat(self, q: str) -> dict:
        messages = [ChatMessage(role=Role.USER, content=q)]
        result = await self.llm.complete(messages)
        return {"reply": result.unwrap().content}


app = Application()
app.add_modules(
    [
        # Local-first. To talk to a hosted provider instead, set
        # `provider="openai"` (or "anthropic", "groq", ...) and supply
        # the matching API key.
        LLMModule.configure(
            ClientConfig(
                provider="ollama",
                model="llama3.2",
                api_base="http://localhost:11434",
                api_key="ollama",
            )
        ),
        WebModule.configure(controllers=[ChatController]),
    ]
)

run_server(app, port=8000)
```

→ http://localhost:8000/chat?q=hello
> No API key needed if you're pointing at a local model. To talk to a hosted provider instead, set `provider="openai"` (or `"anthropic"`, `"groq"`, …), drop `api_base`, and supply the matching API key — or let `LLMModule.configure()` read the whole block from `QK_AI_LLM__*` env vars.

what just happened?

- `Application.boot` assembled two modules — an LLM client and a web server — into one container and started them together.
- `LLMModule.configure(...)` declared a provider, a model, and an endpoint. No SDK, no per-provider code.
- `ChatController` resolved `LLMClientProtocol` by type from the container. Swap the provider; the controller never changes.

```text
quadkit-ai
├── umbrella        entry point · discovers subsystems
├── llm             provider-agnostic clients
├── agents          tools, react, and beyond
├── rag             chunkers, embedders, retrieval pipelines
├── memory          working, episodic, semantic stores
├── skills          versioned agent capabilities
├── session         conversation state and resumption
├── mcp             model-context-protocol clients
├── workers         background AI jobs
├── observability   tracing and metrics
├── feedback        quality loops
├── guard           input/output safety gates
├── governance      policy, audit, budgets
├── evaluation      evals and quality gates
├── prompt          versioned prompt templates
├── relay           protocol conversion engine
└── relay-gateway   HTTP gateway for relay
```

## what's in the box

AI packages included in this repository live under [`packages/`](https://github.com/dbtinoy-/quadkit/tree/main/packages). API stability is not guaranteed between releases.

- **`quadkit-ai`** — the coordinator (this package)
- **`quadkit-ai-llm`** — provider-agnostic clients for Ollama, OpenAI, Anthropic, Groq, Mistral, and more
- **`quadkit-ai-agents`** — tools, react, and beyond
- **`quadkit-ai-rag`** — chunkers, embedders, retrieval pipelines
- **`quadkit-ai-memory`** — working, episodic, semantic stores
- **`quadkit-ai-mcp`** — model-context-protocol clients
- **`quadkit-ai-guard`** — input/output safety gates
- **`quadkit-ai-governance`** — policy, audit, budgets
- **`quadkit-ai-evaluation`** — evals and quality gates

Additional integrations may exist outside the exported repository; do not
assume they are published or installed with this coordinator.

## early on purpose

APIs may shift before 1.0. Pin compatible versions and verify the packages
available from your package index before deploying.

## pointers

- full docs → [docs.quadkit.dev](https://docs.quadkit.dev)
- the stable core → [quadkit](https://github.com/dbtinoy-/quadkit)
- the packages in this repository → [packages/](https://github.com/dbtinoy-/quadkit/tree/main/packages)