# quadkit-ai-evaluation

AI Evaluation framework for the Quadkit Framework.

---

## Overview

AI Evaluation framework for the Quadkit Framework. Provides evaluators harness, and metrics — all wired through the DI container via `EvaluationModule`. Zero-config usage starts with sensible defaults.

## Install

```bash
uv add quadkit-ai-evaluation
```

## Quick Start

```python
from quadkit import Application
from quadkit.di.module import Module, module

from quadkit.ai.evaluation import EvaluationModule
from quadkit.ai.evaluation.config import EvaluationConfig


@module(imports=[EvaluationModule.configure(EvaluationConfig(default_threshold=0.8))])
class AppModule(Module):
    pass


async with Application.boot(modules=[AppModule]) as app:
    # use app.container to resolve services
    ...
```

## Configuration

> **Zero-config usage:** Call `EvaluationModule.configure()` with no arguments to use defaults.

### Option 1 — YAML file

```yaml
# application.yaml
ai_evaluation:
  enabled: true
  default_threshold: 0.8
```

### Option 2 — Profiles + Environment Variables *(recommended)*

```bash
export QK_AI_EVALUATION__DEFAULT_THRESHOLD=0.8
# Environment variables for each field
```

### Option 3 — Python

```python
from quadkit.ai.evaluation.config import EvaluationConfig
from quadkit.ai.evaluation import EvaluationModule

config = EvaluationConfig(
    default_threshold=0.8,
)
EvaluationModule.configure(config)
```

### Config reference

| Field | Default | Env var | Description |
|-------|---------|---------|-------------|
| `enabled` | `True` | `QK_AI_EVALUATION__ENABLED` | Enable the evaluation subsystem |
| `default_threshold` | `0.8` | `QK_AI_EVALUATION__DEFAULT_THRESHOLD` | Score threshold for passing |
| `include_metadata` | `True` | `QK_AI_EVALUATION__INCLUDE_METADATA` | Include metadata in reports |
| `max_samples` | `None` | `QK_AI_EVALUATION__MAX_SAMPLES` | Max samples per run |
| `max_retries` | `3` | `QK_AI_EVALUATION__MAX_RETRIES` | Max retries for failed evaluations |
| `timeout_seconds` | `30` | `QK_AI_EVALUATION__TIMEOUT_SECONDS` | Execution timeout |

## Module Factory Methods

| Method | Description |
|--------|-------------|
| `EvaluationModule.configure(config)` | Configure with explicit settings |
| `EvaluationModule.stub()` | No-op for testing |

## Key Features

- **5 evaluator types**: Criteria, QA, Embedding Distance, String Distance, Trajectory
- **Evaluation harness**: Run datasets against models with configurable evaluators
- **Metrics**: Pass/fail, score-based, and threshold evaluation
- **Embedding support**: Semantic similarity via embeddings

## Testing

```python
async with Application.boot(modules=[EvaluationModule.stub()]) as app:
    # your test code
    ...
```

## Key Source Files

| File | What it contains |
|------|-----------------|
| `src/quadkit/ai/evaluation/module.py` | `EvaluationModule.configure()` and `EvaluationModule.stub()` |
| `src/quadkit/ai/evaluation/config.py` | `EvaluationConfig` |
| `src/quadkit/ai/evaluation/di/provider.py` | `EvaluationProvider` — registers and boots |
| `src/quadkit/ai/evaluation/evaluators/` | Evaluator implementations |
| `src/quadkit/ai/evaluation/harness/` | Evaluation harness and runner |
| `src/quadkit/ai/evaluation/exceptions.py` | Full exception hierarchy |