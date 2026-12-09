# quadkit-ai-memory

AI memory system for the Quadkit Framework — episodic, semantic, and working memory

---

## Overview

Three-tier AI memory system for the Quadkit Framework. Provides working, episodic, and semantic memory with pluggable backends, optional consolidation scheduling, token-aware context assembly, and multi-source retrieval — composed through `MemoryModule`. Zero-config usage is process-local and does not provide persistence.


> Full documentation: [docs.quadkit.dev](https://docs.quadkit.dev)
## Install

```bash
uv add quadkit-ai-memory
# Optional extras
uv add "quadkit-ai-memory[redis]"
```

## Quick Start

```python
from quadkit import Application
from quadkit.di.module import Module, module

from quadkit.ai.memory import MemoryModule
from quadkit.ai.memory.config import MemoryConfig


@module(imports=[MemoryModule.configure(MemoryConfig(default_backend="in_memory"))])
class AppModule(Module):
    pass


async with Application.boot(modules=[AppModule]) as app:
    # use app.container to resolve services
    ...
```

## Configuration

> **Zero-config usage:** Call `MemoryModule.configure()` with no arguments to use defaults.

### Option 1 — YAML file

```yaml
# application.yaml
ai_memory:
  default_backend: "in_memory"
  ttl_seconds: 2592000
  consolidation:
    enabled: true
    interval_seconds: 3600.0
```

### Option 2 — Profiles + Environment Variables *(recommended)*

```bash
export QK_AI_MEMORY__DEFAULT_BACKEND=in_memory
# Environment variables for each field
```

### Option 3 — Python

```python
from quadkit.ai.memory.config import MemoryConfig
from quadkit.ai.memory import MemoryModule

config = MemoryConfig(
    default_backend="in_memory",
)
MemoryModule.configure(config)
```

### Explicit custom store and upgrade note

The module only automatically constructs the in-memory backend. Previously,
requesting `cache`, `database`, `vector` or an unrecognized name logged a
warning and silently used in-memory storage. **Those values now fail startup**
instead of losing the requested persistence semantics. `custom` also fails unless
the host supplies a store. This is a breaking change: audit existing configs,
including environment overrides, and reconcile any data that may have lived only
in old process memory before deployment.

Construct and initialize the backend and its dependencies in the host, then pass
it explicitly. For example, with an already constructed cache implementing
`CacheBackendProtocol`:

```python
from quadkit.ai.memory import MemoryModule
from quadkit.ai.memory.backends.cache import CacheMemoryBackend
from quadkit.ai.memory.config import MemoryConfig

# cache is configured, initialized, and owned by the host.
backend = CacheMemoryBackend(cache, ttl=3600)
module = MemoryModule.configure(
    MemoryConfig(default_backend="custom"), store=backend,
    enable_consolidation=False,
)
```

The same instance is used for the memory-store binding, episodic layer,
retriever and scheduler. Do not replace the DI binding afterward: already
constructed services would still use the originally supplied object. The host
owns connection setup, health policy, access control and shutdown. The provider
probes the store for health, but a successful probe does not prove persistence,
isolation, retention or future availability. Custom stores configure their own
TTL; `MemoryConfig.ttl_seconds` applies only to the built-in in-memory backend.
Semantic facts remain process-local. The module-created scheduler has no owner
list, so it performs no owner sweeps by default; configure an explicit scheduler
separately if needed. A configured cache or vector store has the isolation and
atomicity limitations described below; this wiring does not fix them.

### Config reference

| Field | Default | Env var | Description |
|-------|---------|---------|-------------|
| `enabled` | `True` | `QK_AI_MEMORY__ENABLED` | Enable the AI memory subsystem |
| `default_backend` | `"in_memory"` | `QK_AI_MEMORY__DEFAULT_BACKEND` | `in_memory`, or `custom` with an explicitly supplied store |
| `ttl_seconds` | `2592000` | `QK_AI_MEMORY__TTL_SECONDS` | In-memory entry TTL in seconds (0 = never expire); custom stores configure their own TTL |
| `working.system_prompt_tokens` | `512` | `QK_AI_MEMORY__WORKING__SYSTEM_PROMPT_TOKENS` | Fixed token allocation for system prompt |
| `working.recent_turns_fraction` | `0.4` | `QK_AI_MEMORY__WORKING__RECENT_TURNS_FRACTION` | Fraction of remaining budget for recent turns |
| `episodic.default_top_k` | `10` | `QK_AI_MEMORY__EPISODIC__DEFAULT_TOP_K` | Default number of episodes to retrieve |
| `semantic.min_confidence` | `0.5` | `QK_AI_MEMORY__SEMANTIC__MIN_CONFIDENCE` | Minimum confidence score for stored facts |
| `consolidation.enabled` | `True` | `QK_AI_MEMORY__CONSOLIDATION__ENABLED` | Whether automatic background consolidation is active |
| `consolidation.interval_seconds` | `3600.0` | `QK_AI_MEMORY__CONSOLIDATION__INTERVAL_SECONDS` | How often to run a consolidation pass |

## Module Factory Methods

| Method | Description |
|--------|-------------|
| `MemoryModule.configure(config, enable_consolidation, *, store=None)` | Configure memory services and an optional host-owned store |
| `MemoryModule.stub(config)` | Test-friendly module with in-memory backends |

## Key Features

- **Three-tier memory**: Working (context assembly), Episodic (conversation episodes), Semantic (entity facts)
- **Pluggable backends**: in-memory by default; cache, database and vector backend objects can be explicitly supplied
- **Token budget allocation**: Distributes available tokens across memory sources
- **Optional consolidation**: Background scheduling requires appropriate owner discovery and deployment configuration
- **Retrieval**: `MemoryRetriever` queries its configured sources and applies relevance ranking
- **Dynamic pruning**: `DynamicContextPruner` fits context into hard token limits

## Security

**Do not use `VectorMemoryBackend` alone as a tenant-isolation boundary.**
By default, vector upserts and deletes are unscoped ID-only operations, so a
conflicting or foreign ID can affect another owner's data. Search rejects
reserved `owner_id`/`collection` filters and fails on hits with missing or
mismatched scope, but this does not authorize callers or secure writes.

As an opt-in defense against accidental cross-scope mutations, the pgvector
`DocumentVectorStoreAdapter` supports conditional mutations:

```python
from quadkit.ai.memory.backends.vector import VectorMemoryBackend

# adapter is an initialized DocumentVectorStoreAdapter; embed is a trusted
# async embedding function. The host manages both lifecycles and credentials.
backend = VectorMemoryBackend(
    adapter, embed_fn=embed, scoped_mutations=True, versioned_clear=True,
)
```

In this mode each pgvector upsert and delete matches the stored JSON
`owner_id` and `collection` in the mutation statement. Upsert refuses an ID
already owned by a different scope or with missing/malformed scope; delete
returns successfully for an absent or foreign ID without distinguishing them.
IDs are still globally unique in the table: two owners cannot both store the
same ID. This is **not** a database authorization boundary: unscoped adapter
APIs, other writers, privileged SQL, triggers, row security, fallback stores,
or malicious custom capability implementations can bypass or affect it. The
host must authenticate and authorize the requested owner, isolate credentials
and storage where required, and fence older/unscoped writers. Other adapters
must implement `ScopedVectorMutations` with the documented atomic semantics;
checking for methods at construction cannot verify those semantics. Existing
rows require an offline ownership/scope audit before enabling this mode; no
migration or automatic repair is supplied.

Vector `clear` is best effort over IDs successfully indexed by this process,
not a complete inventory. With `versioned_clear=True` (requires scoped
mutations and a `VersionedScopedVectorMutations` implementation), each write
adds a fresh `_quadkit_memory_generation` JSON string and clear matches that
tag together with ID and scope. A delayed clear therefore cannot delete a newer
cooperative write with a different tag. This metadata key is reserved for this
feature; the tag is not a secret or an authorization token. Writers that reuse
or alter tags, custom implementations, triggers and unscoped SQL can defeat the
condition. Normal `delete(id, owner)` is **not** version-fenced, and clearing a
fallback store remains a separate, unfenced operation.

For an explicit cooperative generation lifecycle, the pgvector adapter also
supports `create_versioned`, `replace_versioned` and `delete_versioned` on a
`VectorMemoryBackend` configured with both flags above **and no fallback**.
Use a newly generated UUID4 hex string for every attempted new generation;
retain it in a trusted, durable application record. For example, with an
existing `MemoryEntry` named `entry` and an updated entry with the same ID and
owner named `updated_entry`:

```python
from uuid import uuid4

first = uuid4().hex
# Host durably records the intended ID, scope, generation and operation first.
if await backend.create_versioned(entry, first):
    next_generation = uuid4().hex
    # Host durably records this new intent before attempting replacement.
    if await backend.replace_versioned(updated_entry, first, next_generation):
        # Host records the result and reconciles any uncertain outcome.
        deleted = await backend.delete_versioned(
            entry.id, entry.owner_id, next_generation,
        )
```

The example is schematic: branch on each result and coordinate durable token
storage and recovery in the host. Create inserts only if the globally unique ID
is absent; replace and delete each match the ID, exact scope and expected
generation in one PostgreSQL statement. A `True` acknowledges the statement,
not necessarily commit of any enclosing transaction. `False` is a zero-row acknowledgement
and does not distinguish absence, foreign scope, a different generation or a
suppressing trigger. Errors, timeouts or cancellation can follow a committed
statement; do not infer rollback or blindly retry. Fence writers and reconcile
the authoritative row and application record before acting. Generations must
never be reused for a different write: reuse permits ABA and invalidates the
condition. Storing the token separately is not atomic with the vector mutation. A host
transaction rollback also does not roll back this backend's process-local clear
hints. These methods do not authorize callers, protect against unscoped/privileged
writers or triggers, or fence the normal `store`/`delete` APIs. In particular,
ordinary `store` can overwrite a same-scope generation. Custom adapters must
implement `ConditionalVersionedScopedVectorMutations`; method presence does not
prove its semantics. Conditional writes still update only the process-local
clear hint after an observed success; delayed or lost acknowledgements and
cross-process writes can leave incomplete or stale hints.

The default `versioned_clear=False` retains ID-only clear behavior, including
the same-scope replacement race. No mode discovers records from earlier
processes or failed/interrupted writes, and concurrent or out-of-order
completions can leave incomplete local hints. A successful clear, including one
that matches zero rows, does not prove complete deletion or remove backups.
Lost replies and cancellation can follow committed operations; reported vector
failure retains local hints. Fence writers and reconcile authoritative data
before retrying; even versioned retry does not fence fallback or uncooperative
writers, and no retention or erasure guarantee is implied.

**Cache memory upgrade:** its legacy keys concatenate owner and entry IDs with
`:`; an entry for owner `index` can also collide with another owner's index.
The backend now rejects owners or entry IDs containing `:`, and reserves the
owner `index`. It checks index shape and observed entry owner/ID before reads
and mutations. This is a breaking restriction, not automatic migration. Safe
legacy IDs retain their existing keys; ambiguous IDs or indexes now fail rather
than being silently remapped. An absent index can still hide orphaned entries.

Before upgrading, stop and fence all old writers, inventory keys and indexes,
and reconcile ambiguous/collided or orphaned data against an authoritative
source. Do not infer ownership from an ambiguous key or assume overwritten data
can be recovered. Migrate affected identities using a reviewed offline procedure
or start a separately isolated empty store after deciding the data disposition;
there is no built-in migration or rollback tool. Index read-modify-write and
entry/index updates are not atomic; concurrent writes, cancellation or lost
replies can lose index updates or leave partial state. Read-before-mutation
checks are not protection against concurrent old, privileged or untrusted
writers. Use separate stores and credentials when tenant isolation is required,
and enforce trusted identities and authorization outside this backend.

Retention and expiry depend on the backend; expiry filtering is not necessarily
physical deletion, and backups can restore deleted data. Semantic facts are
process-local. Validate authorization, backend behavior and retention in the
actual deployment; do not log raw memory content by default.

## Testing

```python
async with Application.boot(modules=[MemoryModule.stub()]) as app:
    # your test code
    ...
```

## Key Source Files

| File | What it contains |
|------|-----------------|
| `src/quadkit/ai/memory/module.py` | `MemoryModule` — DI module factory methods |
| `src/quadkit/ai/memory/config.py` | `MemoryConfig` and tier-specific config classes |
| `src/quadkit/ai/memory/di/provider.py` | `MemoryProvider` — wires all protocols and services |
| `src/quadkit/ai/memory/working/manager.py` | `WorkingMemoryManager` — context assembly |
| `src/quadkit/ai/memory/episodic/store.py` | `EpisodicMemoryStore` — episode storage |
| `src/quadkit/ai/memory/semantic/store.py` | `SemanticMemoryStore` — fact storage |
| `src/quadkit/ai/memory/consolidation/consolidator.py` | `MemoryConsolidator` — consolidation pipeline |
| `src/quadkit/ai/memory/retrieval/retriever.py` | `MemoryRetriever` — multi-source retrieval |
