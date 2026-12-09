# Installation

## Requirements

- **Python >= 3.11** — every published distribution shares this floor,
  taken from each package's `requires-python` metadata.
- [uv](https://docs.astral.sh/uv/) (recommended) or `pip`.

No database, cache, message broker, or any other external service is
needed to install the packages, follow the quickstart, or run the test
harness — the defaults are self-contained and work offline.

## Install

```bash
# uv (recommended)
uv add "quadkit[web]"

# pip
pip install "quadkit[web]"
```

`quadkit[web]` is the batteries-included web stack: the core framework
plus `quadkit-web` with the [Granian](https://github.com/emmett-framework/granian)
server backend. That single dependency line is all the
[first app](./first-app.md) needs.

## The 25 public-use packages

The public-use set contains these 25 independently versioned distributions.
This is not an assertion that every candidate is published. Check index
availability and dependency floors before installation; see
[stability and compatibility](../reference/stability.md).

| Distribution | Install command | Provides |
| --- | --- | --- |
| `quadkit` | `pip install quadkit` | DI container, application lifecycle, configuration, `Result` |
| `quadkit-contracts` | `pip install quadkit-contracts` | Protocols, shared types, exceptions — zero runtime dependencies |
| `quadkit-web` | `pip install quadkit-web` | Async web layer: controllers, routing, middleware, OpenAPI |
| `quadkit-testing` | `pip install quadkit-testing` | Test harnesses, fakes, and web test clients |
| `quadkit-cli` | `pip install quadkit-cli` | Project scaffolding, generators, and dev commands |
| `quadkit-sql` | `pip install quadkit-sql` | Async SQL databases: engines, repositories, migrations |
| `quadkit-auth` | `pip install quadkit-auth` | Authentication and authorization: sessions, tokens, RBAC |
| `quadkit-cache` | `pip install quadkit-cache` | Multi-backend caching: in-memory, Redis, memcached |
| `quadkit-storage` | `pip install quadkit-storage` | Blob and object storage backends (local, S3, GCS, Azure, R2) |
| `quadkit-events` | `pip install quadkit-events` | Event bus and event store: publish, subscribe, replay |
| `quadkit-tasks` | `pip install quadkit-tasks` | Background tasks and scheduling |
| `quadkit-http` | `pip install quadkit-http` | Outbound HTTP client: pooling, retries, streaming |
| `quadkit-monitor` | `pip install quadkit-monitor` | Metrics and runtime monitoring |
| `quadkit-ai-llm` | `pip install quadkit-ai-llm` | LLM provider contracts and runtime |
| `quadkit-ai-agents` | `pip install quadkit-ai-agents` | Agent runtime |
| `quadkit-ai-mcp` | `pip install quadkit-ai-mcp` | MCP integration |
| `quadkit-workflow` | `pip install quadkit-workflow` | Workflow runtime (installation does not enable features) |
| `quadkit-notification` | `pip install quadkit-notification` | Notification runtime |
| `quadkit-ai` | `pip install quadkit-ai` | AI coordinator: wires the AI subsystems into the container |
| `quadkit-ai-guard` | `pip install quadkit-ai-guard` | Input/output safety gates |
| `quadkit-ai-governance` | `pip install quadkit-ai-governance` | Policy, audit, and budgets |
| `quadkit-ai-memory` | `pip install quadkit-ai-memory` | Working, episodic, and semantic memory stores |
| `quadkit-ai-rag` | `pip install quadkit-ai-rag` | Chunkers, embedders, and retrieval pipelines |
| `quadkit-ai-evaluation` | `pip install quadkit-ai-evaluation` | Eval suites and quality gates |
| `quadkit-vector` | `pip install quadkit-vector` | Vector store integrations |

Internal dependencies point inward only: `quadkit`,
`quadkit-web`, `quadkit-testing`, and `quadkit-cli` all resolve
`quadkit-contracts` from the package index — never from a workspace
checkout.

## Notable extras

Install extras with the familiar bracket syntax — for example
`pip install "quadkit-web[uvicorn]"`. Each extra is declared in that
package's `pyproject.toml`.

| Extra | Adds |
| --- | --- |
| `quadkit[web]` | `quadkit-web[granian]` — the full web stack with the default server |
| `quadkit[test]` | Core test dependencies |
| `quadkit-web[uvicorn]` / `[hypercorn]` | Alternative ASGI server backends |
| `quadkit-web[templates]` | Server-side template rendering |
| `quadkit-web[websocket]` | WebSocket support |
| `quadkit-testing[web]` | The web test client extras |

The server backend is selected automatically (Granian, then Uvicorn) and
can be pinned in [configuration](./configuration.md).

## Verify the install

```bash
python -c "from quadkit import Application; print(Application)"
```

Then continue to [your first app](./first-app.md).
