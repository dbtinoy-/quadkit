"""Identity-bound, fail-closed checkpoints for in-process pipelines."""

from __future__ import annotations

from copy import deepcopy
import hashlib
from typing import TYPE_CHECKING, Any

from quadkit import serialization as json
from quadkit.contracts.workflow.content_checkpoint import ContentCheckpointKey
from quadkit.result import Ok

if TYPE_CHECKING:
    from quadkit.contracts.infra.cache import CacheBackendProtocol
    from quadkit.primitives.pipeline import PipelineContext

_FORMAT = "quadkit-pipeline-v2"
_PREFIX = "quadkit:workflow:pipeline:checkpoint:v2:"


class PipelineCheckpointError(Exception):
    """A sanitized checkpoint boundary failure; effects may already have happened."""


def _text(value: object) -> str:
    if type(value) is not str or not value:
        raise ValueError("Invalid checkpoint identity")
    encoded = value.encode("utf-8")
    if len(encoded) > 512:
        raise ValueError("Invalid checkpoint identity")
    return value


def _validate_json(value: dict[str, Any]) -> None:
    ContentCheckpointKey.compute("quadkit.pipeline.validation", None, value, "v1", {})


def prepare_checkpoint(
    name: str,
    context: PipelineContext,
    checkpoint_id: str | None,
    checkpoint_version: str | None,
    graph: list[dict[str, Any]],
    fail_fast: bool,
) -> tuple[str, str, dict[str, str]]:
    """Validate and detach input, and create a graph/processor-bound identity."""
    try:
        name, checkpoint_id, checkpoint_version = (
            _text(name),
            _text(checkpoint_id),
            _text(checkpoint_version),
        )
        if (
            type(fail_fast) is not bool
            or type(context.pipeline_name) is not str
            or type(context.step_results) is not dict
            or type(context.metadata) is not dict
        ):
            raise ValueError("Invalid checkpoint context")
        initial: dict[str, Any] = {
            "pipeline_name": context.pipeline_name,
            "step_results": context.step_results,
            "metadata": context.metadata,
        }
        # Validate before deepcopy so custom copy hooks are never used here.
        _validate_json(initial)
        snapshot = deepcopy(initial)
        key = ContentCheckpointKey.compute(
            "quadkit.workflow.pipeline",
            None,
            snapshot,
            checkpoint_version,
            {"pipeline_name": name, "graph": graph, "fail_fast": fail_fast},
        )
        operation_hash = hashlib.sha256(
            b"quadkit-pipeline-operation-v2\0" + checkpoint_id.encode("utf-8")
        ).hexdigest()
        identity = {
            "operation": operation_hash,
            "input": key.input_hash.hex(),
            "configuration": key.config_hash.hex(),
        }
        context.step_results = snapshot["step_results"]
        context.metadata = snapshot["metadata"]
        return _PREFIX + operation_hash, f"pipeline:checkpoint:{name}", identity
    except Exception:  # noqa: BLE001 — user-owned input and hooks may contain secrets
        raise PipelineCheckpointError(
            "Pipeline checkpoint configuration invalid"
        ) from None


async def load_checkpoint(
    store: CacheBackendProtocol,
    key: str,
    legacy_key: str,
    identity: dict[str, str],
    dependencies: dict[str, tuple[str, ...]],
) -> dict[str, Any]:
    """Reject old, malformed, mismatched or dependency-incomplete records."""
    try:
        legacy = await store.get(legacy_key)
        if not isinstance(legacy, Ok) or legacy.unwrap() is not None:
            raise ValueError("Legacy checkpoint exists or read failed")
        response = await store.get(key)
        if not isinstance(response, Ok):
            raise TypeError("Invalid cache response")
        raw = response.unwrap()
        if raw is None:
            return {}
        if not isinstance(raw, (str, bytes)):
            raise TypeError("Invalid encoding")
        data = json.loads(raw)
        if (
            type(data) is not dict
            or set(data) != {"format", "identity", "completed"}
            or data["format"] != _FORMAT
            or data["identity"] != identity
            or type(data["completed"]) is not dict
        ):
            raise ValueError("Invalid checkpoint")
        completed = data["completed"]
        if any(name not in dependencies for name in completed):
            raise ValueError("Unknown step")
        if any(
            dep not in completed for name in completed for dep in dependencies[name]
        ):
            raise ValueError("Incomplete dependency history")
        _validate_json({"completed": completed})
        return completed
    except Exception:  # noqa: BLE001 — provider replies may contain sensitive data
        raise PipelineCheckpointError("Pipeline checkpoint load failed") from None


async def save_checkpoint(
    store: CacheBackendProtocol,
    key: str,
    identity: dict[str, str],
    completed: dict[str, Any],
) -> None:
    """Persist only strict JSON results and an exact successful acknowledgement."""
    try:
        _validate_json({"completed": completed})
        response = await store.set(
            key,
            json.dumps_str(
                {"format": _FORMAT, "identity": identity, "completed": completed}
            ),
        )
        if not isinstance(response, Ok) or response.unwrap() is not None:
            raise ValueError("Invalid cache acknowledgement")
    except Exception:  # noqa: BLE001 — provider replies may contain sensitive data
        raise PipelineCheckpointError("Pipeline checkpoint save failed") from None


async def clear_checkpoint(store: CacheBackendProtocol, key: str) -> None:
    """Delete a completed checkpoint with a strict boolean acknowledgement."""
    try:
        response = await store.delete(key)
        if not isinstance(response, Ok) or type(response.unwrap()) is not bool:
            raise ValueError("Invalid cache acknowledgement")
    except Exception:  # noqa: BLE001 — provider replies may contain sensitive data
        raise PipelineCheckpointError("Pipeline checkpoint clear failed") from None
