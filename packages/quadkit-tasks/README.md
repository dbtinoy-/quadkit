# quadkit-tasks

Background task processing for Quadkit Framework — Scheduling, workers, and job queues

---

## Overview

quadkit-tasks provides background task execution, scheduling, and async job queues with support for Redis, RabbitMQ, PostgreSQL, and in-memory backends. It features configurable retry policies, priority queues, rate limiting, and cron scheduling. All services are wired via `TaskProvider`, which registers task protocols with the DI container.

> Full documentation: [oridecon.dev/quadkit](https://oridecon.dev/quadkit)
## Install

```bash
uv add quadkit-tasks
# Optional extras
uv add "quadkit-tasks[redis]"     # Redis backend
uv add "quadkit-tasks[rabbitmq]"  # RabbitMQ backend
uv add "quadkit-tasks[codegen]"   # CLI code-generation templates (jinja2)
```

## Quick Start

```python
from quadkit import Application
from quadkit.tasks import TasksModule


async def main() -> None:
    async with Application.boot(
        modules=[
            TasksModule.configure(
                worker_count=2,
                enable_scheduler=True,
                task_packages=["app.tasks"],
            )
        ]
    ) as app:
        # ... schedule and enqueue background tasks ...
        ...


if __name__ == "__main__":
    import asyncio

    asyncio.run(main())
```

## Configuration

> **Zero-config usage:** Call `TasksModule.configure()` with no arguments to use defaults.

### Option 1 — YAML file

```yaml
# application.yaml
tasks:
  backend:
    type: redis
    redis_url: redis://localhost:6379/0
  worker:
    worker_count: 4
    max_concurrent_tasks: 10
  scheduler:
    enabled: true
    timezone: UTC
```

### Option 2 — Profiles + Environment Variables *(recommended)*

```bash
export QK_TASKS__ENABLED=true
export QK_TASKS__BACKEND__TYPE=memory
```

> `QK_TASKS__*` variables feed `TaskConfig` via the container's `QuadkitConfig`;
> the `configure()` arguments (`queue`, `worker_count`, `enable_scheduler`,
> `task_modules`, `task_packages`) take precedence for runtime wiring.

### Option 3 — Python

```python
from quadkit.tasks import TasksModule
from quadkit.tasks.backends.memory import MemoryTaskQueue

# Defaults: in-memory queue, 1 worker, scheduler enabled
TasksModule.configure()
TasksModule.configure(
    queue=MemoryTaskQueue(),
    worker_count=4,
    enable_scheduler=True,
    task_modules=["app.tasks.cleanup_task"],
)
```

### Config reference

| Field | Default | Env var | Description |
|-------|---------|---------|-------------|
| `backend.type` | `memory` | `QK_TASKS__BACKEND__TYPE` | Queue backend (`redis`, `rabbitmq`, `postgres`, `memory`) |
| `backend.redis_url` | `redis://localhost:6379` | `QK_TASKS__BACKEND__REDIS_URL` | Redis connection URL |
| `backend.redis_lease_seconds` | `300` | `QK_TASKS__BACKEND__REDIS_LEASE_SECONDS` | Experimental `redis_leased` lease duration; not renewed |
| `backend.amqp_url` | `amqp://localhost` | `QK_TASKS__BACKEND__AMQP_URL` | AMQP connection URL |
| `worker.worker_count` | `1` | `QK_TASKS__WORKER__WORKER_COUNT` | Number of worker coroutines in this process |
| `worker.max_concurrent_tasks` | `10` | `QK_TASKS__WORKER__MAX_CONCURRENT_TASKS` | Max tasks executed in parallel per worker |
| `worker.default_timeout` | `300` | `QK_TASKS__WORKER__DEFAULT_TIMEOUT` | Task execution timeout in seconds |
| `worker.max_payload_bytes` | `1048576` | `QK_TASKS__WORKER__MAX_PAYLOAD_BYTES` | Largest serialized task payload accepted at enqueue (1 MiB) |
| `scheduler.enabled` | `true` | `QK_TASKS__SCHEDULER__ENABLED` | Enable cron-based task scheduling |
| `scheduler.timezone` | `UTC` | `QK_TASKS__SCHEDULER__TIMEZONE` | Timezone for cron schedule evaluation |

### Queue delivery and recovery limits

A worker acknowledges a delivery after successful execution and negatively
acknowledges terminal failure after failure handling. A graceful cancellation
during handler execution attempts to requeue the delivery; drain waits for an
active dequeue, handler and settlement until its timeout. Requeue on cancellation
is best-effort; timeout and shutdown depend on cancellation-cooperative backend
and handler code. Failed or interrupted settlement can have an unknown outcome.
Handlers must tolerate duplicate execution when using a recoverable backend.
The queue-assigned identifier returned by `TaskProvider.enqueue_job` can differ
from the original job's ID, depending on the backend.

A queue is a bounded control channel, not a data store, so **every backend
refuses a job whose serialized payload exceeds
`worker.max_payload_bytes` (default 1 MiB)**. The size is measured on the JSON
encoding the backend actually moves, and the check runs at enqueue — before the
job is copied to the heap, written to a Redis hash, published to a broker, or
inserted as `jsonb` — so the rejection is a synchronous
`TaskValidationError` (`QK_ERR_TASK_008`) that arrives while the caller can
still act on it. Without it, the same payload fails *later* and less clearly:
the memory backend holds it for the whole time it is queued, Redis re-reads it
on every claim, and RabbitMQ only rejects the message at publish time against a
broker-side `max_message_size` (16 MiB by default) — after the producer already
committed the work.

Put large artefacts in object storage and enqueue a reference (a key or URL)
instead of the artefact itself. Raise the limit only with a matching broker
frame limit and memory budget; the bound is per job, not per process.

These transitions do **not** make every backend crash-safe. Memory queues and
the default worker-pool DLQ are process-local. The Redis queue has no automatic
recovery of a job left in its processing hash by a killed worker; its dequeue
also has a gap between removing a pending item and recording it as processing.
Do not assume distributed retries, durable failure storage, exactly-once
execution or in-flight crash recovery from these interfaces alone. Retry behavior
also depends on the actual retry policy supplied to the worker; setting a job's
`max_retries` by itself does not install one. Verify your backend, deployment and
idempotency strategy before relying on them.

## Module Factory Methods

| Method | Description |
|--------|-------------|
| `TasksModule.configure(queue=None, worker_count=1, enable_scheduler=True, task_modules=None, task_packages=None)` | Configure queue settings and task autodiscovery roots |
| `TasksModule.stub()` | Minimal config for testing |

## Key Features

- **Multiple backends** — Redis, RabbitMQ, PostgreSQL (transactional), in-memory
- **Retry policies** — Configurable `retries`, `backoff`, `max_delay` per task
- **Dead-letter queue** — Failed jobs routed to DLQ for inspection / replay
- **Priority queues** — `Priority` levels (`LOW`, `NORMAL`, `HIGH`, `CRITICAL`) ordered via heap; custom queue names supported
- **Rate limiting** — Per-queue and per-task throughput caps
- **Concurrency** — Bounded worker pool with backpressure
- **Cron scheduling** — Cron-expression task scheduling via `@scheduled` decorator
- **Observability** — in-process dashboard and execution history
  (`quadkit.tasks.observability`). This package emits **no** Prometheus series
  and serves **no** HTTP endpoint, including no `/health/tasks` route; earlier
  revisions of this file claimed both. If you need scraped metrics, export them
  from `quadkit.tasks.observability` in your own monitor backend. Health is
  whatever your application reports about the worker and queue — this package
  gives you `get_task_count()` and the DLQ inspection APIs to build it on.

## Testing

```python
async with Application.boot(modules=[TasksModule.stub()]) as app:
    # your test code
    ...
```

## Key Source Files

| File | What it contains |
|------|----------------|
| `src/quadkit/tasks/module.py` | `TasksModule` class with factory methods |
| `src/quadkit/tasks/di/provider.py` | `TasksProvider` — wires task protocols into DI container |
| `src/quadkit/tasks/config.py` | `TaskConfig` and sub-config classes |
| `src/quadkit/tasks/backends/` | Backend implementations (memory, redis, rabbitmq, postgres) |
| `src/quadkit/tasks/scheduling/` | Cron scheduler and scheduled task decorators |
| `src/quadkit/tasks/background_task_manager.py` | `BackgroundTaskManager` — lifecycle-aware task tracking (QK-006) |
| `src/quadkit/tasks/scheduled_worker.py` | `ScheduledWorker` + `OnErrorPolicy` — periodic worker base class (QK-005) |

## BackgroundTaskManager

A container-injectable service for fire-and-go tasks that ensures no task handle is lost and all pending work is cancelled on framework shutdown.

```python
from quadkit.tasks import BackgroundTaskManager


class MyService:
    def __init__(self, task_manager: BackgroundTaskManager) -> None:
        self._tasks = task_manager

    async def kick_off_work(self) -> None:
        self._tasks.track(self._do_something())

    async def kick_off_named_work(self) -> None:
        self._tasks.track_named("my-named-job", self._do_something())

    async def check_pending(self) -> int:
        return self._tasks.pending_count


# In your Provider.shutdown():
await task_manager.shutdown(timeout=30.0)
```

Register as a singleton in your provider:

```python
from quadkit.tasks import BackgroundTaskManager
from quadkit.di.provider import Provider


class MyProvider(Provider):
    async def register(self, container):
        container.singleton(BackgroundTaskManager, BackgroundTaskManager())

    async def shutdown(self):
        mgr = await self._container.resolve(BackgroundTaskManager)
        await mgr.shutdown(timeout=30.0)
```

## ScheduledWorker

A base class for services that run a cycle of work on a fixed interval — replacing hand-rolled `while not stop_event` loops.

```python
from quadkit.tasks import BackgroundTaskManager, OnErrorPolicy, ScheduledWorker


class RetentionWorker(ScheduledWorker):
    interval_seconds = 3600.0  # run every hour
    initial_delay_seconds = 5.0  # wait 5 s before the first cycle
    on_error_policy = OnErrorPolicy.LOG_AND_CONTINUE  # (default)

    async def run_cycle(self) -> None:
        await self._repo.delete_expired_records()


# In your provider.boot():
task_manager = await container.resolve(BackgroundTaskManager)
self._worker = RetentionWorker(task_manager=task_manager)
await self._worker.start()

# In your provider.shutdown():
await self._worker.stop()
```

Override at construction time to tune per-instance without subclassing:

```python
worker = RetentionWorker(
    task_manager=task_manager,
    interval_seconds=300.0,
    max_jitter_seconds=30.0,
    on_error_policy=OnErrorPolicy.BACKOFF,
)
```

`OnErrorPolicy` values:

| Value | Behaviour on `run_cycle` error |
|---|---|
| `LOG_AND_CONTINUE` | Log the exception and resume on the next interval (default). |
| `BACKOFF` | Log and double the sleep time (up to 10× interval). |
| `STOP` | Log and stop the worker permanently. |
### Experimental leased Redis queue (source only)

`RedisLeasedTaskQueue` is a separate experiment, available by selecting backend
`redis_leased` or by explicitly constructing the class. It is not the default
`redis` backend and does not migrate legacy queues. It requires
`quadkit-tasks[redis]` and a compatible Redis server permitting `EVAL` and `TIME`.
In workspace source, a producer-only process can select it with:

```yaml
tasks:
  backend:
    type: redis_leased
    queue_name: shared-jobs
    redis_lease_seconds: 600
  worker:
    worker_count: 0
  scheduler:
    enabled: false
```

Set `QK_TASKS__BACKEND__REDIS_URL` to the actual shared Redis endpoint in each
process (rather than putting credentials in a checked-in file). Configure a
separate worker process with the same Redis endpoint and queue name, registered
handlers, a positive worker count, and scheduler disabled. Configuration does
not itself launch a separate process. Do not enable multiple schedulers without
independent coordination; scheduler ownership is not implemented here. Named
backends accept `redis_lease_seconds` too. The 300-second default is not a safe
universal choice and equals the default task timeout: choose a longer duration
than the actual longest execution and settlement, including operational margin.
The config accepts finite values from 0.05 to 86400 seconds. Production
placeholder checks cover `redis_leased` both as the main and named backend. They
check only the exact built-in default (and missing named URLs), are not a
connection/security audit, and must be invoked by the caller.

Alternatively, source-code experiments can construct the queue via:

```python
from quadkit.tasks.backends.redis_leased import RedisLeasedTaskQueue

queue = RedisLeasedTaskQueue(
    redis_url="redis://localhost:6379/0", queue_name="tasks", lease_seconds=300
)
# Pass queue explicitly to TasksModule.configure(queue=queue, ...), or to TaskProvider.
```

Atomic Redis scripts enqueue, claim, recover expired leases on a subsequent
`dequeue`, and settle with a per-claim token and Redis server time. The queue
supports priority, scheduled timestamps and duplicate-ID refusal while a job
exists. The same instance may be shared among workers on one event loop; do not
share it across event loops. A stale or expired owner cannot settle a reclaimed
job. Local Redis process tests exercised recovery after a killed worker, plus
fencing, concurrent claims and simulated lost responses. A second test used YAML,
real DI registration, a producer-only provider and a two-worker provider pool in
separate processes, including SIGKILL during a handler and replacement recovery.

This is **at-least-once, experimental behavior**, not exactly-once processing:
leases are not renewed and a slow or partitioned worker may execute alongside
its replacement. Choose a lease longer than the maximum execution plus settlement
time, and make handlers and external side effects idempotent. Recovery requires
a live poller and surviving Redis data; configure Redis durability and eviction
appropriately. A lost enqueue or settlement response has an unknown outcome;
blind retries can duplicate side effects. The task result store and default DLQ
are not durable, and failure routing and settlement are not atomic. The queue
is not an audit log: acknowledged/discarded jobs are removed, job status is not
updated and counts exclude expired leases until recovery. `clear` and `delete_job`
can invalidate live deliveries but cannot stop their handlers.

Names are restricted to letters, digits, `_`, `-` and `.`, priorities to
integers from -255 to 255, and an individual namespace has a finite sequence of
one trillion transitions before it refuses further additions/requeues/recovery.
Recovery and scheduled promotion process batches of 100 per dequeue, so strict
priority across a large expired/delayed backlog is not guaranteed. Redis scripts
are atomic against interleaving but do not roll back earlier commands on server
errors; avoid external mutations of queue keys and provision sufficient memory.
A corrupt/unreadable payload can repeatedly expire and be retried; there is no
poison-message quarantine. A large set of outstanding local claims may cause a
long Redis script scan. Enqueue hooks run after the Redis write and can fail
after the job was accepted. Redis Cluster, persistence/failover, long-running
workloads and production operational behavior have not been validated. The
source code has not been released as a package, and generated generic worker
exports remain disabled.
