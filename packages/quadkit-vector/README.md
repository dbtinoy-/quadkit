# quadkit-vector

Vector storage infrastructure for the Quadkit Framework with Qdrant, ChromaDB,
PGVector, Pinecone, and in-memory backends. Provides embedding clients, vector
search, hybrid retrieval, reranking, and Named DI multi-store support.

---

## Overview

Vector storage infrastructure for the Quadkit Framework with Qdrant, ChromaDB, PGVector, Pinecone, and in-memory backends. Provides embedding clients, vector search, hybrid retrieval, reranking, and Named DI multi-store support.

**Architecture note**: This package provides infrastructure and data-layer
functionality for vector storage and retrieval. While it is commonly used by AI
and RAG features (`quadkit-ai-rag`), it is a general-purpose vector database
abstraction suitable for any use case requiring semantic search, similarity
matching, or high-dimensional data storage.

> Full documentation: [docs.quadkit.dev](https://docs.quadkit.dev)


## Install

```bash
uv add quadkit quadkit-vector

# With Qdrant support
uv add "quadkit-vector[qdrant]"

# With ChromaDB support
uv add "quadkit-vector[chroma]"

# With PGVector support (requires quadkit-sql for database access)
uv add "quadkit-vector[pgvector]"

# With Pinecone support (installs the canonical `pinecone>=6` package)
uv add "quadkit-vector[pinecone]"

# With Weaviate support
uv add "quadkit-vector[weaviate]"

# With the OpenAI-compatible embedding HTTP client (aiohttp)
uv add "quadkit-vector[embed]"

# With the vector CLI
uv add "quadkit-vector[cli]"

# Everything
uv add "quadkit-vector[all]"
```

## Quick Start

```python
import asyncio

from quadkit import Application
from quadkit.contracts.data.vector import (
    CollectionConfig,
    SearchQuery,
    VectorRecord,
    VectorStoreProtocol,
)
from quadkit.vector import VectorModule


async def main() -> None:
    async with Application.boot(modules=[VectorModule.stub()]) as app:
        store = await app.container.resolve(VectorStoreProtocol)

        # Create a collection
        await store.create_collection(
            CollectionConfig(name="documents", dimension=1536)
        )

        # Upsert vectors through the collection handle
        collection = await store.get_collection("documents")
        await collection.upsert(
            [
                VectorRecord(
                    id="doc1",
                    vector=[0.1] * 1536,
                    metadata={"title": "Document 1", "category": "tech"},
                ),
                VectorRecord(
                    id="doc2",
                    vector=[0.2] * 1536,
                    metadata={"title": "Document 2", "category": "science"},
                ),
            ]
        )

        # Search
        results = await collection.search(SearchQuery(vector=[0.15] * 1536, top_k=5))

        for result in results:
            print(f"{result.id}: {result.metadata['title']} (score: {result.score})")


if __name__ == "__main__":
    asyncio.run(main())
```

## Scoped pgvector mutations

`DocumentVectorStoreAdapter.upsert_scoped` and `delete_scoped` opt into
conditional pgvector mutations on both `owner_id` and `collection` JSON fields.
An upsert of one document rejects a conflicting ID with a different or missing
scope; a delete affects only IDs whose scope matches and returns a count, with
zero indistinguishable from an absent or foreign ID. IDs are still globally
unique within the physical table. `VectorMemoryBackend` can opt in with
`scoped_mutations=True`; the default adapter methods remain unscoped.
For an additional cooperative clear fence, `versioned_clear=True` writes a
fresh `_quadkit_memory_generation` tag and calls `delete_scoped_versions`,
which matches ID, scope and tag atomically. The tag is not a security token.
The adapter also offers `insert_scoped_generation` (insert only if the global
ID is absent) and `replace_scoped_generation` (replace only if ID, scope and
expected generation match). Each uses a single statement and returns a boolean
row-count acknowledgement; `False` does not reveal why no row changed and
`True` does not establish that an enclosing transaction committed. The memory
backend exposes these through its explicit `create_versioned` and
`replace_versioned` APIs, plus `delete_versioned`. Fresh unique tags and durable
caller-side reconciliation are essential; these methods are not automatic locks.

These methods are cooperative safeguards, not tenant authorization. Other
adapter/collection methods and SQL can bypass them; hosts must validate trusted
identities, constrain database access and fence old writers. Lost replies or
cancellation can follow a committed statement. Direct ID deletion and fallback clear are not version-fenced; old/uncooperative
writers, reused tags and database triggers can bypass the condition. Retention,
complete deletion, migrations and failover require separate handling. Review
existing data and deployed writers before enabling.

## Configuration

> **Zero-config usage:** Call `VectorModule.configure()` with no arguments to start
> with all built-in defaults — no config file or environment variables needed.
> See the [Config reference](#config-reference) below for all default values.

### Option 1 — YAML file *(use when config lives in a single explicit file)*

Declare config in a YAML file loaded at a fixed, explicit path.  `QK_*`
environment variables override YAML values at startup.

`config_section = "vector"` is already set on this class — `section=` can be
omitted in all calls.  Pass an explicit `section=` only to override the
default (e.g. when this config is nested under a non-standard key).

```yaml
# application.yaml — copy example.yaml for a fully-annotated starting point
vector:
  backend: "qdrant"             # memory, pgvector, pinecone, qdrant, chroma
  default_dimension: 1536       # 1536 = OpenAI text-embedding-3-small
  upsert_batch_size: 100
  qdrant:
    url: "http://localhost:6333"
    api_key: null               # QK_VECTOR__QDRANT__API_KEY
```
Then load and wire it in your composition root:

```python
from quadkit.vector.config import VectorConfig
from quadkit.vector import VectorModule

config = VectorConfig.from_yaml("application.yaml")
app.add_module(VectorModule.configure(config))
```

Environment variables override YAML values and use the `QK_VECTOR__` prefix:

```bash
QK_VECTOR__BACKEND=qdrant
```

### Option 2 — Profiles + Environment Variables *(recommended for production, staging, Docker, CI/CD)*

Loads a base `application.yaml`, then overlays an environment-specific
file (`application.production.yaml`, `application.staging.yaml`, etc.)
based on the `QK_PROFILE` environment variable.  `QK_*` env vars are
applied last as the final override layer.

```bash
# Set QK_VECTOR__* env vars before starting the process
export QK_VECTOR__ENABLED=true
```

```python
from quadkit.vector.config import VectorConfig
from quadkit.vector import VectorModule

config = VectorConfig.from_env_profile()
app.add_module(VectorModule.configure(config))
```

> **Loading order:** `application.yaml` (base) →
> `application.{profile}.yaml` (overlay, if `QK_PROFILE` is set) →
> `QK_*` environment variables (final override).  Missing files are
> silently skipped so this is safe to call in all environments.

### Option 3 — Python *(use when config is dynamic or computed at boot)*

Build config in code at boot time. Use this when settings are **derived at
runtime** — e.g. secrets fetched from a vault, per-tenant configurations,
or when you need multiple module instances with different settings.

```python
from quadkit.vector import VectorModule
from quadkit.vector.config import QdrantConfig, VectorConfig

app.add_module(
    VectorModule.configure(
        VectorConfig(
            backend="qdrant",
            qdrant=QdrantConfig(
                url="http://localhost:6333",
            ),
        )
    )
)
```

### Config reference

#### VectorConfig

Top-level configuration loaded from `application.yaml`'s `vector:` key or from
`QK_VECTOR__*` environment variables.

| Field | Default | Env var | Description |
|-------|---------|---------|-------------|
| `enabled` | `True` | `QK_VECTOR__ENABLED` | Enable the vector store subsystem |
| `backend` | `"memory"` | `QK_VECTOR__BACKEND` | Vector store backend (`"memory"`, `"qdrant"`, `"chroma"`, `"pgvector"`, `"pinecone"`) |
| `default_distance_metric` | `DistanceMetric.COSINE` | `QK_VECTOR__DEFAULT_DISTANCE_METRIC` | Default distance metric for new collections |
| `default_index_type` | `IndexType.HNSW` | `QK_VECTOR__DEFAULT_INDEX_TYPE` | Default index type for new collections |
| `default_dimension` | `1536` | `QK_VECTOR__DEFAULT_DIMENSION` | Default vector dimension (matches OpenAI text-embedding-ada-002) |
| `upsert_batch_size` | `100` | `QK_VECTOR__UPSERT_BATCH_SIZE` | Number of vectors per upsert batch |
| `max_retries` | `3` | `QK_VECTOR__MAX_RETRIES` | Maximum number of retries for operations |
| `retry_delay` | `0.5` | `QK_VECTOR__RETRY_DELAY` | Delay between retries in seconds |
| `pgvector` | `PgVectorConfig()` | — | PGVector-specific settings |
| `pinecone` | `PineconeConfig()` | — | Pinecone-specific settings |
| `qdrant` | `QdrantConfig()` | — | Qdrant-specific settings |
| `weaviate` | `WeaviateConfig()` | — | Weaviate-specific settings |
| `memory` | `MemoryConfig()` | — | In-memory-specific settings |
| `backends` | `[]` | — | List of `NamedVectorConfig` entries for multi-store support |
| `tenancy` | `VectorTenancyConfig()` | — | Per-tenant collection isolation (`VectorTenancyConfig`) |
| `collection_name` | `"default"` | `QK_VECTOR__COLLECTION_NAME` | Default collection name for AI-layer operations |
| `enable_cache` | `False` | `QK_VECTOR__ENABLE_CACHE` | Enable embedding caching (requires a `CacheBackend` binding) |
| `cache_ttl` | `86400` | `QK_VECTOR__CACHE_TTL` | Embedding cache TTL in seconds (default: 24 hours) |

When `backends` is non-empty, each entry is registered under
`Annotated[VectorStoreProtocol, Named(entry.name)]`. The first entry (or the
one with `primary=True`) also receives the unnamed `VectorStoreProtocol`
binding for backward compatibility.

#### Backend-Specific Configuration

##### QdrantConfig

| Field | Default | Env var | Description |
|-------|---------|---------|-------------|
| `url` | `"http://localhost:6333"` | `QK_VECTOR__QDRANT__URL` | Qdrant server URL |
| `api_key` | `None` | `QK_VECTOR__QDRANT__API_KEY` | Qdrant API key (optional) |
| `grpc_port` | `6334` | `QK_VECTOR__QDRANT__GRPC_PORT` | gRPC port for Qdrant |
| `prefer_grpc` | `True` | `QK_VECTOR__QDRANT__PREFER_GRPC` | Whether to prefer gRPC over HTTP |
| `timeout` | `30.0` | `QK_VECTOR__QDRANT__TIMEOUT` | Request timeout in seconds |

##### PgVectorConfig

| Field | Default | Env var | Description |
|-------|---------|---------|-------------|
| `database` | `"primary"` | `QK_VECTOR__PGVECTOR__DATABASE` | Name of the database backend from `db.backends` to use |
| `schema` | `"public"` | `QK_VECTOR__PGVECTOR__SCHEMA` | Database schema for vector tables |
| `default_lists` | `100` | `QK_VECTOR__PGVECTOR__DEFAULT_LISTS` | Default number of lists for IVFFlat index |
| `default_probes` | `10` | `QK_VECTOR__PGVECTOR__DEFAULT_PROBES` | Default number of probes for IVFFlat index |
| `default_ef_search` | `64` | `QK_VECTOR__PGVECTOR__DEFAULT_EF_SEARCH` | Default ef_search for HNSW index |
| `table_prefix` | `"vec_"` | `QK_VECTOR__PGVECTOR__TABLE_PREFIX` | Prefix for vector storage tables |
| `create_extension` | `True` | `QK_VECTOR__PGVECTOR__CREATE_EXTENSION` | Whether to create pgvector extension if missing |

**Note**: PGVector requires `quadkit-sql` and a configured `DatabaseProviderProtocol`.
The `database` field refers to a named database backend from `db.backends`.

PGVector upsert uses one parameterized PostgreSQL statement through the provider.
The built-in PostgreSQL driver and SQL service participate in their managed host
transaction; absent an enclosing transaction, a successful statement commits
normally. PostgreSQL executes that statement atomically, but a reported error,
timeout, lost reply, cancellation or unexpected row count can leave its outcome
unknown. Inspect and reconcile before retrying: an upsert replaces any existing record with the same ID.

A batch now rejects duplicate IDs and more than 8,191 records; split larger
batches explicitly, understanding that separate calls are not one atomic batch.
The provider must report successful execution and the exact affected-row count.
Collection/index names and numeric DDL inputs are validated before any DDL;
collection creation still uses multiple statements, so a later failure can leave
an earlier table or index behind. Inspect partial schema before retrying.

Vector IDs are **not** protected by an owner predicate on upsert or delete. Do
not use a shared collection as a tenant-isolation boundary without independently
isolated storage, credentials and authorization. These checks do not establish
durability, safe failover or exactly-once effects.

##### PineconeConfig

| Field | Default | Env var | Description |
|-------|---------|---------|-------------|
| `api_key` | `""` | `QK_VECTOR__PINECONE__API_KEY` | Pinecone API key (required) |
| `environment` | `""` | `QK_VECTOR__PINECONE__ENVIRONMENT` | Pinecone environment (e.g., `"us-west1-gcp"`) |
| `index_name` | `""` | `QK_VECTOR__PINECONE__INDEX_NAME` | Name of the Pinecone index |
| `namespace` | `""` | `QK_VECTOR__PINECONE__NAMESPACE` | Default namespace for the index |
| `timeout` | `30.0` | `QK_VECTOR__PINECONE__TIMEOUT` | Request timeout in seconds |
| `pool_threads` | `4` | `QK_VECTOR__PINECONE__POOL_THREADS` | Number of threads for the connection pool |

##### MemoryConfig

| Field | Default | Env var | Description |
|-------|---------|---------|-------------|
| `max_collections` | `100` | `QK_VECTOR__MEMORY__MAX_COLLECTIONS` | Maximum number of collections in memory |
| `max_vectors_per_collection` | `100,000` | `QK_VECTOR__MEMORY__MAX_VECTORS_PER_COLLECTION` | Maximum number of vectors per collection |

#### NamedVectorConfig

Configuration for a single named vector store backend (used in multi-store setups):

| Field | Description |
|-------|-------------|
| `name` | Unique backend identifier (used as the `Named()` DI key) |
| `primary` | Whether this backend also receives the unnamed `VectorStoreProtocol` binding |
| `backend` | Vector store driver for this named backend |
| `pgvector` | `PgVectorConfig` for this backend |
| `pinecone` | `PineconeConfig` for this backend |
| `qdrant` | `QdrantConfig` for this backend |
| `memory` | `MemoryConfig` for this backend |

**Example multi-store setup**:

```python
from quadkit.vector.config import (
    NamedVectorConfig,
    PgVectorConfig,
    QdrantConfig,
    VectorConfig,
)

VectorModule.configure(
    VectorConfig(
        backends=[
            NamedVectorConfig(
                name="primary",
                primary=True,
                backend="qdrant",
                qdrant=QdrantConfig(
                    url="http://qdrant-primary:6333",
                ),
            ),
            NamedVectorConfig(
                name="rag",
                backend="pgvector",
                pgvector=PgVectorConfig(
                    database="rag",
                    schema="vectors",
                ),
            ),
        ]
    )
)
```

Inject named stores:

```python
from typing import Annotated
from quadkit.contracts.data.vector.protocols import VectorStoreProtocol
from quadkit.di.markers import Named


class MyService:
    def __init__(
        self,
        store: VectorStoreProtocol,  # primary
        rag: Annotated[VectorStoreProtocol, Named("rag")],
    ) -> None:
        self.store = store
        self.rag = rag
```

## Module Factory Methods

| Method | Description |
|--------|-------------|
| `VectorModule.configure(config=None, enable_reranking=False)` | Vector store with explicit `VectorConfig`; registers `VectorStoreProtocol` and `VectorCollectionProtocol`. `enable_reranking` enables cross-encoder reranking of retrieval results |
| `VectorModule.stub(config=None)` | In-memory backend with no external service dependencies, for tests |

## Key Features

- **Multi-backend vector storage** — Qdrant, ChromaDB, PGVector, Pinecone, and in-memory backends
- **Embedding client** — OpenAI-compatible async client for generating embeddings (`OpenAICompatibleEmbeddingClient`)
- **Embedding cache** — In-memory and persistent caching to reduce embedding API calls (`EmbeddingCache`, `InMemoryEmbeddingCache`)
- **Vector search** — Similarity search with metadata filtering and distance metrics
- **Hybrid retrieval** — BM25 + vector search with reciprocal rank fusion (`HybridRetriever`, `BM25Retriever`, `RRFReranker`)
- **Reranking** — Cross-encoder reranking, diversity reranking, and similarity reranking for improved relevance (`CrossEncoderReranker`, `DiversityReranker`, `RerankerPipeline`)
- **Metadata filtering** — Structured filtering on metadata fields with backend-specific filter compilers
- **Named DI multi-store** — Multiple vector stores registered as `Annotated[VectorStoreProtocol, Named("rag")]`
- **Collection management** — Create, delete, list collections with automatic schema inference
- **Batch operations** — Efficient batch upsert, delete, and search with configurable batch sizes
- **Distance metrics** — Cosine, Euclidean, and dot product similarity metrics
- **Index types** — HNSW, IVFFlat, and backend-specific index configuration

## Testing

```python
async with Application.boot(modules=[VectorModule.stub()]) as app:
    store = await app.container.resolve(VectorStoreProtocol)
    # Test with the in-memory backend
    ...
```

## Key Source Files

| File | What it contains |
|------|-----------------|
| `src/quadkit/vector/module.py` | `VectorModule.configure()` and `.stub()` |
| `src/quadkit/vector/config.py` | `VectorConfig`, `VectorTenancyConfig`, `NamedVectorConfig`, backend configs |
| `src/quadkit/vector/di/provider.py` | `VectorProvider` boot and registration |
| `src/quadkit/vector/di/factories.py` | Factory functions for creating vector stores |
| `src/quadkit/vector/backends/qdrant/` | Qdrant backend implementation |
| `src/quadkit/vector/backends/pgvector/` | PGVector backend implementation |
| `src/quadkit/vector/backends/pinecone/` | Pinecone backend implementation |
| `src/quadkit/vector/backends/chroma.py` | ChromaDB backend implementation |
| `src/quadkit/vector/backends/memory.py` | In-memory backend implementation |
| `src/quadkit/vector/tenancy/` | Tenancy resolver, decorator, and Pinecone namespace resolver |
| `src/quadkit/vector/embedding/client.py` | `OpenAICompatibleEmbeddingClient` |
| `src/quadkit/vector/embedding/cache.py` | Embedding cache implementations |
| `src/quadkit/vector/search/hybrid.py` | Hybrid retrieval and BM25 |
| `src/quadkit/vector/search/reranking.py` | Reranking strategies |
| `src/quadkit/vector/adapters/vector_store.py` | `VectorStoreAdapter` |
| `src/quadkit/vector/adapters/document_store.py` | `DocumentVectorStoreAdapter` |