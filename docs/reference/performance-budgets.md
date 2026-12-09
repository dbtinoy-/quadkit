# Performance measurements

`benchmarks/measure.py` is an informational smoke measurement, not a
production performance or capacity guarantee. The private release workflow and
public validation workflow are configured to run it against installed wheels;
actual hosted runs and their results must be checked in CI. A failed measurement
fails the step, but a +50% warning relative to the historical baseline does not.

## Workload

The script measures a small application with a single controller and two routes:

- Median application/test-harness boot across three boots, and the first
  in-process GET response after the first boot.
- Sequential POST p50, p95 and p99 over 200 requests after 10 warmup GETs,
  plus total batch time. The nearest-rank p95 and p99 have limited statistical
  precision with 200 samples.
- Peak Python allocations traced by `tracemalloc` across a separate boot and
  50 GETs; this is **not** process RSS or total memory use.
- Wall-clock cost of `import quadkit` and `import quadkit.testing` in fresh
  interpreters (median of five), CLI version startup, and CLI project generation.
- Per-operation cost on the in-memory cache (`cache_set_ms`, `cache_get_ms`),
  the in-process event bus (`event_publish_ms`, `event_publish_handle_ms`),
  a SQLite insert+select round trip (`sql_repo_crud_ms`), and the offline
  LLM call path — `CharEstimateCounter` token counting and the
  `SecurePromptTemplate` injection scan (`llm_token_count_ms`,
  `llm_prompt_sanitize_ms`). No provider, network or external service is
  contacted, so these measure framework work rather than vendor or network
  latency. Redis/PostgreSQL backends and real model calls are **not** covered.

The stateless benchmark temporarily forces CSRF off while measuring and restores
the previous environment afterward. It checks HTTP status codes and a generated
project manifest, and test-harness shutdown uses the same event loop as boot,
including on request failure. The installed-file check imports package roots
before the boot measurement, so that measurement is not a cold process startup.
This
workload is single-process, in-process, sequential and network-free; it does not
measure a deployed server, concurrency, a database, Redis, event delivery or
real LLM calls. Logging, imports, environment configuration, filesystem cache,
hardware, Python and background load affect the results.

Sub-millisecond metrics are timed as batches of 200 operations and reported as
a median batch cost divided by the batch size. Timing single sub-microsecond
calls put the measurement's own overhead on the same order as the work and
produced 30-80% run-to-run spread; batching brought the recorded metrics to
about 2-11% spread across five process runs on one machine.

## Historical comparison

`benchmarks/baselines.json` records numbers for QuadKit **0.0.3**; the source
record does not specify a reproducible runner or complete environment. Treat it
as historical, not an approved 0.0.60 target. The script prints a version
mismatch and a warning above 150% for matching numeric fields; the comparison
is not meaningful across non-equivalent workloads or machines. The p99 metric
has no historical baseline. No current p95/p99 SLO or automatic regression gate
is established.

`benchmarks/service-baselines.json` records the cross-service metrics
separately. It is a **candidate record, not an authoritative baseline**: it was
measured on a single machine, it is not approved by the review above, and it is
deliberately kept out of `baselines.json` so the historical 0.0.3 record stays
untouched. Pass `--service-baseline benchmarks/service-baselines.json` to
compare against it; the same +50% warn-only policy applies. `event_publish_ms`
is measured and printed but never recorded: publishing with no subscriber moved
between 0.008 and 0.014 ms within a single process (about 70% spread), so no
threshold on it would mean anything. Controlled-runner baselines, Redis and
PostgreSQL latency, and real LLM provider latency remain open.

## Running locally

Install the public distributions and run from the public workspace:

```bash
python benchmarks/measure.py --require-installed --require-cli \
  --json results.json --baseline benchmarks/baselines.json
```

The installed check compares the loaded module files with their installed
metadata file lists, and the combined flags require a CLI in the interpreter's
scripts directory. It is a source-leak guard, not artifact provenance or a
security sandbox. Without the flags, an unavailable CLI is reported as skipped
and source-checkout execution is possible. A CLI found on PATH that fails is an
error, not a successful skipped measurement. Do not overwrite the historical
baseline until a representative, repeatable methodology has been reviewed.
