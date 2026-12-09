# Performance measurements

`measure.py` exercises application boot, in-process HTTP requests, traced
Python allocation peaks, fresh interpreter imports and CLI startup/scaffolding.
It reports 200 sequential POST samples after warmup, including p50, p95 and
p99. It also times per-operation framework work on the in-memory cache, the
in-process event bus, a SQLite insert+select round trip and the offline LLM
call path (token counting and the prompt injection scan); sub-millisecond
metrics are timed as batches so the measurement overhead does not dominate.
See [performance measurements](../docs/reference/performance-budgets.md)
for the workload and its limitations.

```bash
python benchmarks/measure.py --json results.json --baseline benchmarks/baselines.json
# Release-style wheel and CLI checks:
python benchmarks/measure.py --require-installed --require-cli --baseline benchmarks/baselines.json
```

The public validation workflow and private release verification configure this
as a wheel-only informational measurement. `--require-installed` verifies the
benchmarked QuadKit modules against their installed distribution file lists;
`--require-cli` refuses a missing CLI, and the combined flags require it to
come from the current environment. A broken CLI, invalid baseline, failed
measurement or missing dependency fails the command. Threshold warnings do
not fail it. Local invocations without these flags can use a source checkout
and omit an unavailable CLI; results are not directly comparable to wheels.

`baselines.json` contains historical version 0.0.3 numbers, not a current or
hardware-normalized performance target. The script reports version mismatch
and prints warnings for metrics above 150% of those numbers, but differences
in code, workload, Python, hardware or contention make these warnings only
investigation prompts. Do not use them as performance claims or a release
threshold. To establish a useful new baseline, first define a controlled runner,
workload and acceptance criteria, collect multiple independent runs, and record
both the environment and measurement method. Changes to the workload make the old
baseline non-comparable.

`service-baselines.json` holds the cross-service metrics as a **candidate**
record from a single machine: it is compared only on request and is not an
approved baseline. `event_publish_ms` (publishing with no subscriber) varies
about 70% within one process, so it is printed but never recorded.

```bash
python benchmarks/measure.py --service-baseline benchmarks/service-baselines.json
```
