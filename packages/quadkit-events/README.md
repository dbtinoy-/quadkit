# quadkit-events

Event Sourcing and CQRS engine for Quadkit Framework — domain events, aggregates, and projections.

---

## Overview

CQRS, Event Sourcing, and messaging for Quadkit — command bus, event bus, event
store, sagas, and projections. Provides a full CQRS stack: a typed command bus, an in-process pub/sub event bus, an append-only event store
(PostgreSQL, SQLite, MongoDB, in-memory), saga orchestration, projections, and
outbox processing.

Use `EventsModule.configure()` to register the event system and dispatch commands
or subscribe to events via decorators.


> Full documentation: [oridecon.dev/quadkit](https://oridecon.dev/quadkit)
## Install

```bash
uv add quadkit-events
# Optional extras (backends, brokers, CLI, encryption)
uv add "quadkit-events[postgres,sqlite,mongo,rabbitmq,kafka,azure,cli,encryption]"
```

## Quick Start

```python
from quadkit import Application
from quadkit.di.module import Module, module
from quadkit.events import EventsModule, EventsConfig


@module(imports=[EventsModule.configure()])
class AppModule(Module):
    pass


async def main():
    async with Application.boot(modules=[AppModule]) as app:
        # your event sourcing code
        ...


if __name__ == "__main__":
    import asyncio

    asyncio.run(main())
```

## Configuration

> **Zero-config usage:** Call `EventsModule.configure()` with no arguments to use defaults (in-memory event store and bus).

### Option 1 — YAML file

```yaml
# application.yaml
events:
  event_store_backend: postgres
  postgres:
    dsn: "${DATABASE_URL}"
```

### Option 2 — Profiles + Environment Variables *(recommended)*

```bash
export QK_EVENTS__EVENT_STORE_BACKEND=postgres
export QK_EVENTS__POSTGRES__DSN="postgresql://user:pass@host/db"
```

### Option 3 — Python

```python
from quadkit.events import EventsConfig, EventsModule, PostgresEventStoreConfig
from quadkit.events.types import EventStoreBackend

config = EventsConfig(
    event_store_backend=EventStoreBackend.POSTGRES,
    postgres=PostgresEventStoreConfig(dsn="${DATABASE_URL}"),
)
EventsModule.configure(config)
```

### Config reference

| Field | Default | Env var | Description |
|-------|---------|---------|-------------|
| `event_store_backend` | `memory` | `QK_EVENTS__EVENT_STORE_BACKEND` | Store backend: `postgres`, `sqlite`, `mongodb`, `memory` |
| `event_bus.max_concurrent_handlers` | `10` | `QK_EVENTS__EVENT_BUS__MAX_CONCURRENT_HANDLERS` | Max concurrent handler tasks |
| `event_bus.enable_dead_letter` | `True` | `QK_EVENTS__EVENT_BUS__ENABLE_DEAD_LETTER` | Send failed events to dead-letter queue |

## Module Factory Methods

| Method | Description |
|--------|-------------|
| `EventsModule.configure(...)` | Configure with explicit EventsConfig |
| `EventsModule.stub()` | In-memory event store for testing |

## WebSocket Event Streaming

`EventWebSocketEndpoint` streams every event published to a
`StreamDispatcher` to connected WebSocket clients in real time.

> **Security:** the endpoint streams **all** dispatched events to every
> connected client, which may include business-sensitive or PII-bearing data.
> It therefore **refuses to start** without an authorization decision: pass an
> `authorize` callback, or opt in explicitly with
> `allow_unauthenticated=True` for a local-dev or test endpoint that untrusted
> networks cannot reach. Constructing it with neither raises `ValueError`.

```python
from quadkit.events.streaming import EventWebSocketEndpoint, StreamDispatcher


def authorize(scope: dict) -> bool:
    headers = dict(scope.get("headers") or [])
    return headers.get(b"authorization") == b"Bearer secret"


dispatcher = StreamDispatcher()
ws_app = EventWebSocketEndpoint(dispatcher, authorize=authorize)
```

The callback receives the ASGI connection `scope` (headers, query
string, client) and may be synchronous or asynchronous; returning a
falsy value rejects the connection with a `4401` close before the
handshake is accepted.

## Key Features

- **Command bus** (`CommandBusImpl`, typed by `CommandBusProtocol`) — Typed async command dispatch with middleware
- **Event bus** (`EventBusImpl`, typed by `EventBusProtocol`) — In-process pub/sub with dead-letter handling
- **EventStore** — Append-only store (PostgreSQL, SQLite, MongoDB, in-memory)
- **Saga** — Long-running process orchestration with compensating transactions
- **Projection** — Read-model rebuilding from event streams
- **Outbox** — Reliable event delivery via transactional outbox pattern
- **Schema migration** — Versioned event schema evolution

## PostgreSQL event cursor and guarded publication

PostgreSQL `global_sequence` is allocated before transaction commit. A later
sequence can commit and be checkpointed while an earlier transaction is still
open; the earlier event can then be missed. PostgreSQL cursor consumers reject
this known-unsafe sequence by default. Unsafe opt-ins accept possible data loss;
existing checkpoints require independent reconciliation. Direct iterators and
custom wrappers may bypass the guards. MongoDB has a separate allocation gap.

The opt-in `GuardedPostgresEventPublication` is a bounded building block, **not**
a replacement for those guards or a standalone delivery service. After installing
and auditing fresh publication and fenced-checkpoint schemas, provide the same
feed configuration and a dedicated primary connection:

```python
from quadkit.events.stores.postgres import GuardedPostgresEventPublication

# config is the same events_table, feed_table, counter_table, checkpoint_table,
# metadata_table and persisted nonzero feed_id used for checkpoint installation.
publication = GuardedPostgresEventPublication(dedicated_connection, **config)
count = await publication.publish_batch(limit=100)
page = await publication.read_batch(after_position=0, limit=100)
report = await publication.audit()
```

Before every operation it locks and checks the configured feed/checkpoint
relations, feed UUID and relation OIDs, primary status, current schema, RLS
flags and expected retention triggers. Publish uses the existing post-commit
algorithm; guarded reads/audits use a repeatable-read snapshot. A late source
commit can receive a later publication position; publication order is not source
commit order. The class can be passed to `PostgresPublishedEventStore`, whose
unsafe-cursor guard stays enabled. The older `PostgresEventPublication` methods
remain unguarded; `GuardedPostgresEventPublisher` guards publishing only.

The opt-in `FencedPublicationWorker` composes a guarded publisher and a fenced
consumer on two dedicated connections. It publishes and transactionally processes
bounded batches until cooperatively stopped. Existing checkpoints are required
by default; creation at zero must be explicitly enabled. The host must verify
both connections reach the same physical database, provide the handler and stop
signal, manage connections, and reconcile unknown outcomes before restart. The
worker neither fences external effects nor automatically retries errors. Stop is
cooperative and can block on in-flight work. See the events guide in the source
repository for setup, shutdown, recovery and deployment constraints.

```python
import asyncio
from uuid import uuid4
from quadkit.events.stores.postgres import (
    FencedPublicationConsumer,
    FencedPublicationWorker,
    GuardedPostgresEventPublisher,
)


async def apply(connection, event):
    await connection.execute(
        "INSERT INTO processed_events (position) VALUES ($1)",
        event["publication_position"],
    )


stop = asyncio.Event()  # Host sets this to stop after the current operation.
worker = FencedPublicationWorker(
    GuardedPostgresEventPublisher(publisher_connection, **config),
    FencedPublicationConsumer(consumer_connection, **config),
    "inventory-projection",
    uuid4(),
    apply,
    create_if_missing=False,  # Requires a previously provisioned checkpoint.
)
report = await worker.run(stop)
```

Only writes through the handler's supplied connection are coupled to its
checkpoint transaction. Claims, publishes, processing and releases can commit
before an error or cancellation is observed. Fence old work, replace uncertain
connections, and independently reconcile feed, checkpoint and effects before
restart. The worker does not renew during a blocked operation; configure
operation timeouts and shutdown deadlines.

These checks do **not** verify physical database identity, role privileges,
writer behavior, retained history or failover. Table owners, function
replacement, privileged SQL, trigger/replication changes and restores can bypass
them. Never share the dedicated connection or assume exactly-once external effects.

The required `ROW EXCLUSIVE` source/feed/counter locks demand write privileges:
for example, granting source INSERT lets the publisher also insert source rows.
Review role separation and its security tradeoff, lock ordering and timeouts.
Failures or cancellation may follow commit; inspect/reconcile the feed before
retrying, and replace the connection after cancellation. Safely cut over only
after fencing old writers/consumers and reconciling prior effects and history;
no checkpoint migration or hosted/failover proof is supplied.

## Use-case generator source references

`quadkit gen use_case` accepts a narrow data-reference vocabulary in its behavior
specification. In aggregate writes, event payloads and job payloads,
`input.<name>` must name an ASCII Python identifier explicitly declared in
`fields_str`. Calls, attribute chains, keywords, unknown inputs and implicit
command metadata are rejected before rendering, including during dry runs or
forced overwrites. A rejected source leaves existing output files unchanged.

For example, `fields_str="title:str"` permits `input.title`, not
`input.title.upper()` or `input.id`. Use `principal` and `clock` for injected
invocation context rather than treating that context as an authored input.
A `principal` source requires `principal_required=true` in every source-bearing
lane (writes, event payloads and job payloads). Merely declaring an input named
`principal_sub` is not authenticated context. Invalid combinations fail before
rendering, including dry runs and forced overwrites. The trusted adapter still
has to authenticate and inject the principal; enabling the flag does not perform
authentication. `clock` continues to add its invocation-time message field.
Aggregate references retain their existing mapping-key semantics.

This validates input references; it does not turn behavior specifications into
an untrusted-code sandbox. Imports and other application wiring remain
application-authored. Standalone event appends/job enqueues remain non-atomic
with the aggregate update, and an event store is not automatically an outbox.

## Testing

```python
async with Application.boot(modules=[EventsModule.stub()]) as app:
    # your test code
    ...
```

## Key Source Files

| File | What it contains |
|------|-----------------|
| `src/quadkit/events/module.py` | EventsModule definition |
| `src/quadkit/events/config.py` | EventsConfig and all config sub-models |
| `src/quadkit/events/di/provider.py` | EventsProvider wiring |
| `src/quadkit/events/buses/` | `CommandBusImpl`, `EventBusImpl`, `QueryBusImpl` implementations |

### Root export convention

Depend on the contracts Protocols (`EventBusProtocol`,
`CommandBusProtocol`, `QueryBusProtocol`) for typing and DI tokens. The
runnable in-process buses are `EventBusImpl`, `CommandBusImpl`, and
`QueryBusImpl`, importable from the root or from
`quadkit.events.buses.<command|event|query>`. (Wave 4 clean break: the old
root short names `EventBus` / `CommandBus` / `QueryBus` were aliases of the
Protocols — same object, misleading name — and were removed. Use the
`*Protocol` names.)
| `src/quadkit/events/stores/` | Event store implementations (memory, postgres, etc.) |

## Standalone related snapshot assignments

The use-case generator can copy allowlisted related-row fields into its own
aggregate. This is a **standalone generator prerequisite**, not enabled
Playground graph/HTTP authoring or automatic relationship discovery. Example
`spec` for `fields_str="category_id:uuid"`:

```python
{
    "validate_inputs": True,
    "typed_outcomes": True,
    "related_reads": [
        {"name": "category", "key": "input.category_id", "fields": ["title"]},
    ],
    "writes": [
        {"field": "category_title", "source": "related.category.title"},
    ],
}
```

Construct the generated handler with `related_category_repository` explicitly.
Its read-only protocol provides async `get(str_key)` returning a Result with a
dictionary row or an exception. The app owns its DI binding, authorization/tenant
scope and field/type/visibility policy. Never inject an unrestricted repository
into an untrusted adapter merely because a caller can supply a row id.

Lookup keys are required declared string/UUID inputs. Aliases/field names are
unique public ASCII snake_case, with closed metadata keys. Empty string keys,
missing rows, read errors and missing allowlisted fields fail before mutation.
All reads run after the operation's existing principal/policy/transition/custom
work refusals and before any aggregate mutation/write. With typed outcomes, read
failures distinguish `related_not_found`, `related_repository_error` and
`invalid_related`. Related references are supported only in writes, not effect
payloads, scalar outputs or other lookup keys.

These are **independent snapshots**. No cross-entity transaction, row lock, retry,
related-row write, join, background synchronization or related authorization is
generated. A related row may change after the read; aggregate CAS does not guard
its version. Values are copied as-is; callers must validate compatibility with
the aggregate's schema. Existing standalone event/job effects remain non-atomic.

### Opt-in scalar target validation for related writes

A standalone spec can add `related_write_checks` to validate copied values before
any aggregate mutation, transition, counter application or persistence:

```python
"related_write_checks": [
    {
        "field": "category_title",
        "type": "str",
        "nullable": False,
        "min_length": 1,
        "max_length": 80,
        "enum": ["News", "Updates"],
    },
]
```

Check `UseCaseGenerator.supports_related_write_checks_v1 is True` before relying
on this metadata; version strings alone do not establish the capability. Basic
input validation must be enabled. When this key is supplied, every related write
must have exactly one target record. Unknown fields/options, unsupported types,
nonboolean nullability, invalid bounds and incomplete coverage fail generation,
including dry runs or forced overwrites. Omit `enum` for unrestricted text.

Supported target types are exact `str`, `int`, `float`, `bool` (no coercion and no
bool-as-int). Nullability is explicit. Text is checked for UTF-8/NUL storage
compatibility, inclusive `min_length`/`max_length` and optional string `enum`.
Numeric types accept inclusive finite `minimum`/`maximum`; floats must be finite.
Failures return `success=False`, with `invalid_related_value` when typed outcomes
are enabled. Error messages do not include copied values.

This checks the **authored target contract**, not a discovered database schema.
Patterns, formats, references, uniqueness and arbitrary/composite target types
are not supported options here; database constraints and row policy remain the
application's responsibility. Unbounded integers are not a portable SQL range
claim. Specs without this optional key retain their prior unchecked behavior.
Normal Playground graph generation is still gated; it does not yet derive these
records from entity constraints. This is not authorization or cross-row atomicity.
