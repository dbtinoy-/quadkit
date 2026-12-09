# quadkit-ai-rag

Retrieval-Augmented Generation (RAG) pipeline for the Quadkit Framework

---

## Overview

RAG (Retrieval-Augmented Generation) pipeline for the Quadkit Framework. Provides a multi-stage, fully configurable pipeline covering ingestion, query processing, retrieval, context optimisation, synthesis, quality assurance, and post-processing — all wired through the DI container via `RAGModule`. Zero-config usage starts with sensible defaults.


> Full documentation: [docs.quadkit.dev](https://docs.quadkit.dev)
## Install

```bash
uv add quadkit-ai-rag
# Optional extras
uv add "quadkit-ai-rag[pdf,web]"
```

| Extra | Contents |
| --- | --- |
| `[pdf]` | `pypdf` — PDF loaders |
| `[web]` | `beautifulsoup4` + `aiohttp` — web scraping |
| `[office]` | `python-docx` + `openpyxl` — Word/Excel loaders |
| `[images]` | `pillow` — image loaders |
| `[ocr]` | `pytesseract` + `pillow` — OCR loaders |
| `[audio]` | `librosa` + `mutagen` + `soundfile` — audio loaders |
| `[video]` | `opencv-python` + `pillow` — video loaders |
| `[transcription]` | `openai-whisper` — speech-to-text |
| `[token]` | `tiktoken` — token counting/chunking |
| `[clip]` | `transformers` + `torch` + `pillow` — CLIP embeddings |
| `[compression]` | `llmlingua` — prompt compression |
| `[reranking]` | `flashrank` — result reranking |
| `[all]` | every loader/ML extra above |
| `[dev]` / `[test]` | tooling bundles |

## Quick Start

```python
from quadkit import Application
from quadkit.di.module import Module, module

from quadkit.ai.rag import RAGModule
from quadkit.ai.rag.config import RAGConfig


@module(
    imports=[
        RAGModule.configure(
            RAGConfig(
                vector_store_type="pgvector",
                collection_name="my_docs",
                top_k=5,
                enable_citations=True,
            )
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

> **Zero-config usage:** Call `RAGModule.configure()` with no arguments to use defaults.

### Option 1 — YAML file

```yaml
# application.yaml
ai_rag:
  vector_store_type: "pgvector"
  collection_name: "my_docs"
  top_k: 5
  embedding_model: "text-embedding-ada-002"
  enable_citations: true
```

### Option 2 — Profiles + Environment Variables *(recommended)*

```bash
export QK_AI_RAG__VECTOR_STORE_TYPE=pgvector
# Environment variables for each field
```

### Option 3 — Python

```python
from quadkit.ai.rag.config import RAGConfig
from quadkit.ai.rag import RAGModule

config = RAGConfig(
    vector_store_type="pgvector",
    collection_name="my_docs",
    top_k=5,
)
RAGModule.configure(config)
```

### Config reference

| Field | Default | Env var | Description |
|-------|---------|---------|-------------|
| `vector_store_type` | `pgvector` | `QK_AI_RAG__VECTOR_STORE_TYPE` | Backend: `pgvector`, `chroma`, `qdrant`, `mock` |
| `collection_name` | `default` | `QK_AI_RAG__COLLECTION_NAME` | Collection / index name |
| `vector_dimension` | `1536` | `QK_AI_RAG__VECTOR_DIMENSION` | Embedding dimension |
| `top_k` | `5` | `QK_AI_RAG__TOP_K` | Documents to retrieve per query |
| `similarity_threshold` | `0.7` | `QK_AI_RAG__SIMILARITY_THRESHOLD` | Minimum similarity score to include |
| `use_hybrid_search` | `True` | `QK_AI_RAG__USE_HYBRID_SEARCH` | Combine semantic + keyword search |
| `embedding_provider` | `openai` | `QK_AI_RAG__EMBEDDING_PROVIDER` | Embedding provider |
| `embedding_model` | `None` | `QK_AI_RAG__EMBEDDING_MODEL` | Embedding model |
| `chunking_strategy` | `recursive` | `QK_AI_RAG__CHUNKING_STRATEGY` | `recursive`, `semantic`, or `token` |
| `chunk_size` | `512` | `QK_AI_RAG__CHUNK_SIZE` | Tokens per chunk |
| `chunk_overlap` | `50` | `QK_AI_RAG__CHUNK_OVERLAP` | Token overlap between chunks |
| `enable_citations` | `True` | `QK_AI_RAG__ENABLE_CITATIONS` | Include source citations in responses |
| `citation_style` | `inline` | `QK_AI_RAG__CITATION_STYLE` | `inline`, `footnote`, or `numbered` |
| `enable_query_expansion` | `True` | `QK_AI_RAG__ENABLE_QUERY_EXPANSION` | Expand queries before retrieval |
| `enable_hyde` | `False` | `QK_AI_RAG__ENABLE_HYDE` | Hypothetical Document Embeddings |
| `synthesis_strategy` | `hybrid` | `QK_AI_RAG__SYNTHESIS_STRATEGY` | `direct`, `extractive`, `abstractive`, `hybrid` |
| `tenancy.enabled` | `False` | — | Enable per-tenant pipeline isolation |

## Module Factory Methods

| Method | Description |
|--------|-------------|
| `RAGModule.configure(config)` | Production pipeline |
| `RAGModule.stub()` | In-memory / no-op pipeline for tests |

## Key Features

- **Multi-stage pipeline**: Ingestion, query processing, retrieval, context optimization, synthesis, quality assurance, post-processing
- **Chunking strategies**: recursive, semantic, token, fixed_size, sliding_window
- **Retrieval**: Vector search with `top_k` / `similarity_threshold` controls
- **Reranking**: FlashRank cross-encoder reranker
- **Synthesis**: Direct, extractive, abstractive, and hybrid synthesizers
- **HyDE support**: Hypothetical Document Embeddings for query expansion
- **Citations**: Inline, footnote, or numbered citation styles
- **Quality assurance**: Faithfulness check and hallucination detection

## Security

Treat ingested documents and retrieved chunks as untrusted data, not system
instructions. Restrict and validate ingestion paths and URLs, apply resource
limits, and test prompt-injection defenses. Enforce authorization and tenant
isolation independently at each storage/retrieval boundary; filters and
citations alone do not establish isolation or factual correctness. Treat chunks,
prompts, traces and logs as potentially sensitive and set access/retention
policies for the actual deployment.

## Testing

```python
async with Application.boot(modules=[RAGModule.stub()]) as app:
    # your test code
    ...
```

## Key Source Files

| File | What it contains |
|------|-----------------|
| `src/quadkit/ai/rag/module.py` | `RAGModule.configure()` and `RAGModule.stub()` |
| `src/quadkit/ai/rag/config.py` | `RAGConfig`, `RAGTenancyConfig`, `PipelineConfig`, all stage configs |
| `src/quadkit/ai/rag/di/provider.py` | `RAGProvider` — registers pipeline and supporting services |
| `src/quadkit/ai/rag/pipeline/` | Stage executor and pipeline runner |
| `src/quadkit/ai/rag/tenancy/` | `TenantScopedRAGPipeline` factory + resolver |
| `src/quadkit/ai/rag/exceptions.py` | Full exception hierarchy |
| `src/quadkit/ai/rag/types.py` | RAG-specific domain types |

## Multi-Tenancy

`quadkit-ai-rag` supports per-tenant pipeline isolation. When tenancy is
enabled, the provider registers a `TenantScopedRAGPipeline` — a caching
wrapper that builds a dedicated `RAGPipelineProtocol` per tenant, with a
tenant-resolved `collection_name`.

> **Note:** Enabling tenancy requires the app-wide `Context` binding, which
> ships with the core bootstrap module (`CoreModule` / `StandardModule` from
> `quadkit.app`). A bare `Application.boot(modules=[RAGModule...])` without
> it fails with `UnresolvableDependencyError: Context`.

### Configuration

```python
from quadkit.ai.rag import RAGModule
from quadkit.ai.rag.config import RAGConfig, RAGTenancyConfig

config = RAGConfig(
    tenancy=RAGTenancyConfig(enabled=True),
    collection_name="my_docs",
)
RAGModule.configure(config)
```

### Per-Tenant Collection Name

Use `RAGConfig.with_collection()` to create configs scoped to different
collection names — handy for dynamic per-tenant pipeline construction:

```python
tenant_config = RAGConfig().with_collection("tenant_a_collection")
```

### Components

| Component | Role |
|-----------|------|
| `RAGTenancyConfig` | Dataclass with `enabled` flag |
| `TenantScopedRAGPipeline` | Caches per-tenant pipelines (LRU eviction) |
| `TemplatedTenantCollectionResolver` | Resolves logical → physical collection name per tenant |


### Index-scoped reasoning and vector-filter contracts

`MultiHopReasoner`, `QueryDecomposer` and `IterativeRefinementReasoner` accept the
keyword `index_name` (default `"default"`). Set it explicitly to the corpus you
intend to search. Engines must implement the canonical index-scoped
`SearchEngineProtocol.search(index, query, limit=...)`; index-less test doubles and
custom adapters must be migrated. Canonical `Result[SearchResponse, SearchError]`
values are unwrapped, document data becomes reasoning context and errors propagate
instead of generating an answer from a failed retrieval. Raw list responses from
index-scoped adapters remain supported; there is no retry omitting the index.

`VectorStoreRetriever` accepts canonical metadata-filter ASTs. Its legacy flat
mapping convenience means equality conditions combined with AND; empty mappings
mean no filter. It forwards the canonical AST rather than backend-specific dicts.
These boundaries have regressions using real SQLite FTS and selected-index checks.
