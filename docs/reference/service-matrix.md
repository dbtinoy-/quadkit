# Backing service matrix

Which external services each published distribution talks to, and how far that
support is actually verified. This page exists because "supports PostgreSQL" and
"has a PostgreSQL driver" are different claims, and a reader choosing a database
deserves to know which one they are being told.

**How to read the "verified" column**

- **CI, real service** — a test in this repository runs against the real server
  in the CI matrix (PostgreSQL, Redis and pgvector are started via
  `tests/docker-compose.yml` with the `core` profile). These are the only claims
  with end-to-end evidence.
- **CI, unit only** — the adapter is exercised against fakes and failure
  doubles. The contract is tested; the wire protocol is not.
- **Declared, not exercised** — the dependency and the adapter exist and the
  code is type-checked, but no CI job starts the service. Read the claim as
  "the code is written", not "this configuration is proven".

Nothing here promises that a given version, extension or hosting provider
works. Where a guarantee does not hold, the class docstring is authoritative —
`FAILURE_SEMANTICS.md` in each package quotes those docstrings.

## Services in use

| Service | Package (extra) | Driver | Verified |
|---|---|---|---|
| **PostgreSQL** | `quadkit-sql` (`postgres`), `quadkit-events` (`postgres`), `quadkit-vector` (`pgvector`), `quadkit-workflow` (lazy) | asyncpg | CI, real service (incl. pgvector) |
| **Redis** | `quadkit-cache` (`redis`), `quadkit-tasks` (`redis`), `quadkit-ai-llm` (`cache`), `quadkit-ai-memory` (`redis`) | redis | CI, real service |
| **SQLite** | `quadkit-sql` (`sqlite`), `quadkit-events` (`sqlite`) | aiosqlite | CI, unit only |
| **MySQL** | `quadkit-sql` (`mysql`) | aiomysql | Declared, not exercised |
| **Kafka** | `quadkit-events` (`kafka`) | aiokafka | Declared, not exercised |
| **RabbitMQ** | `quadkit-events` (`rabbitmq`), `quadkit-tasks` (`rabbitmq`) | aio-pika | Declared, not exercised |
| **MongoDB** | `quadkit-events` (`mongo`) | motor | Declared, not exercised |
| **Azure Service Bus** | `quadkit-events` (`azure`) | azure-servicebus | Declared, not exercised |
| **AWS S3** | `quadkit-storage` (`aws`) | aiobotocore | Declared, not exercised |
| **Google Cloud Storage** | `quadkit-storage` (`gcp`) | gcloud-aio-storage | Declared, not exercised |
| **Azure Blob Storage** | `quadkit-storage` (`azure`) | azure-storage-blob | Declared, not exercised |
| **Qdrant** | `quadkit-vector` (`qdrant`) | qdrant-client | Declared, not exercised |
| **Chroma** | `quadkit-vector` (`chroma`) | chromadb | Declared, not exercised |
| **Pinecone** | `quadkit-vector` (`pinecone`) | pinecone-client | Declared, not exercised |
| **Weaviate** | `quadkit-vector` (`weaviate`) | weaviate-client | Declared, not exercised |
| **Memcached** | `quadkit-cache` (`memcached`) | pymemcache | Declared, not exercised |
| **SMTP** | `quadkit-notification` (no extra) | stdlib `smtplib` | CI, unit only |

## Model providers

`quadkit-ai-llm` ships a provider per extra rather than a single client. Each is
an optional dependency; none is exercised against a live endpoint in CI, which
would require credentials we do not ship.

| Provider | Extra |
|---|---|
| OpenAI | `openai` |
| Anthropic | `anthropic` |
| Ollama | `ollama` |
| Cohere | `cohere` |
| Groq | `groq` |
| Mistral | `mistralai` |
| Hugging Face | `huggingface` |
| Instructor (structured output) | `structured` |

## Service-free packages

`quadkit-contracts` defines the protocols every adapter satisfies and talks to
no service itself. `quadkit`, `quadkit-web`, `quadkit-http`, `quadkit-cli`,
`quadkit-monitor`, `quadkit-ai`, `quadkit-ai-agents`, `quadkit-ai-evaluation`,
`quadkit-ai-governance`, `quadkit-ai-guard`, `quadkit-ai-mcp`,
`quadkit-ai-rag` run in-process; where they need a backend they accept one
through the protocol instead of importing a driver. (`quadkit-workflow` imports
`asyncpg` lazily for its PostgreSQL pause store, so it is listed above.)
`quadkit-testing` ships in-memory doubles so a suite can run all of this with
no service at all.

## Known gaps

1. **Most services are declared and never started in CI.** Twelve of the
   seventeen rows above have no job that runs the real server. A
   wire-protocol change in any of those clients would not be caught here.
2. **No version claim.** The matrix names services, not versions. Each
   package's `pyproject.toml` carries the dependency floor; nothing asserts an
   upper bound or a tested-against version.
3. **No hosted evidence.** "CI" means the workflow in
   `.github/workflows/ci.yml` is configured to run it. Those jobs are the
   authoritative list; this page does not claim they have passed on a hosted
   runner for every package.
