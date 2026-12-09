"""Content-addressed checkpoint primitives for workflow sagas.

Provides the structured key, entry, and store protocol needed for
content-addressed checkpointing where stage outputs are keyed by
``sha256(stage_id || tenant_id || inputs)``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import json as _stdlib_json
import math
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = [
    "ContentCheckpointEntry",
    "ContentCheckpointKey",
    "ContentCheckpointStoreProtocol",
]


def _canonical_json_bytes(obj: Any) -> bytes:
    """Encode a bounded-depth JSON value without implicit type coercion."""
    active: set[int] = set()

    def validate(value: Any, depth: int) -> None:
        if depth > 100:
            raise ValueError("checkpoint input exceeds maximum nesting depth")
        kind = type(value)
        if value is None or kind in (str, bool, int):
            if kind is str:
                value.encode("utf-8")
            return
        if kind is float:
            if not math.isfinite(value):
                raise ValueError("checkpoint input contains nonfinite number")
            return
        if kind not in (dict, list):
            raise TypeError("checkpoint input must use JSON value types")
        identity = id(value)
        if identity in active:
            raise ValueError("checkpoint input contains a cycle")
        active.add(identity)
        try:
            if kind is list:
                for item in value:
                    validate(item, depth + 1)
            else:
                for key, item in value.items():
                    if type(key) is not str:
                        raise TypeError("checkpoint object keys must be strings")
                    key.encode("utf-8")
                    validate(item, depth + 1)
        finally:
            active.remove(identity)

    validate(obj, 0)
    return _stdlib_json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


@dataclass(frozen=True)
class ContentCheckpointKey:
    """Structured key for content-addressed stage outputs.

    The v2 string form encodes stage and tenant as UTF-8 hex and explicitly
    distinguishes global scope from every string tenant. It is not compatible
    with legacy delimiter keys; old entries require a coordinated cutover.
    """

    stage_id: str
    tenant_id: str | None
    input_hash: bytes
    config_hash: bytes

    def __post_init__(self) -> None:
        if not isinstance(self.stage_id, str) or not isinstance(
            self.tenant_id, (str, type(None))
        ):
            raise TypeError("checkpoint stage and tenant must be strings")
        if type(self.input_hash) is not bytes or len(self.input_hash) != 32:
            raise ValueError("checkpoint input hash must be 32 bytes")
        if type(self.config_hash) is not bytes or len(self.config_hash) != 32:
            raise ValueError("checkpoint config hash must be 32 bytes")
        # Reject strings that cannot be canonically encoded as UTF-8.
        self.stage_id.encode("utf-8")
        if self.tenant_id is not None:
            self.tenant_id.encode("utf-8")

    @staticmethod
    def listing_prefix(stage_id: str, tenant_id: str | None = None) -> str:
        """Return a SQL-LIKE-safe prefix; None means every tenant for the stage."""
        if not isinstance(stage_id, str) or not isinstance(
            tenant_id, (str, type(None))
        ):
            raise TypeError("checkpoint stage and tenant must be strings")
        prefix = f"v2|{stage_id.encode('utf-8').hex()}|"
        if tenant_id is not None:
            prefix += f"s{tenant_id.encode('utf-8').hex()}|"
        return prefix

    def as_str(self) -> str:
        """Return a canonical, unambiguous v2 storage key."""
        scope = (
            "n"
            if self.tenant_id is None
            else f"s{self.tenant_id.encode('utf-8').hex()}"
        )
        return f"v2|{self.stage_id.encode('utf-8').hex()}|{scope}|{self.input_hash.hex()}|{self.config_hash.hex()}"

    @classmethod
    def from_str(cls, value: str) -> ContentCheckpointKey:
        """Parse only canonical v2 keys, never guessing ambiguous legacy identity."""
        if not isinstance(value, str):
            raise TypeError("invalid content checkpoint key")
        try:
            marker, stage, scope, input_hash, config_hash = value.split("|")
            if marker != "v2" or not (scope == "n" or scope.startswith("s")):
                raise ValueError("invalid checkpoint key")
            tenant = None if scope == "n" else bytes.fromhex(scope[1:]).decode("utf-8")
            result = cls(
                bytes.fromhex(stage).decode("utf-8"),
                tenant,
                bytes.fromhex(input_hash),
                bytes.fromhex(config_hash),
            )
            if result.as_str() != value:
                raise ValueError("noncanonical checkpoint key")
            return result
        except (TypeError, ValueError, UnicodeError):
            raise ValueError("invalid content checkpoint key") from None

    @classmethod
    def compute(
        cls,
        stage_id: str,
        tenant_id: str | None,
        inputs: dict[str, Any],
        stage_handler_version: str,
        config_affecting_output: dict[str, Any],
    ) -> ContentCheckpointKey:
        """Compute a key using domain-separated, strictly typed JSON inputs.

        Hashes differ from older releases even for the same inputs. Callers
        must coordinate the cutover and reconcile prior side effects before
        allowing checkpoint misses to execute stages again.
        """
        if type(inputs) is not dict or type(config_affecting_output) is not dict:
            raise TypeError("checkpoint inputs and config must be dictionaries")
        if type(stage_handler_version) is not str:
            raise TypeError("checkpoint handler version must be a string")
        input_bytes = _canonical_json_bytes(inputs)
        config_bytes = _canonical_json_bytes(
            {
                "handler_version": stage_handler_version,
                "config": config_affecting_output,
            }
        )
        return cls(
            stage_id=stage_id,
            tenant_id=tenant_id,
            input_hash=hashlib.sha256(
                b"quadkit-checkpoint-input-v3\0" + input_bytes
            ).digest(),
            config_hash=hashlib.sha256(
                b"quadkit-checkpoint-config-v3\0" + config_bytes
            ).digest(),
        )


@dataclass(frozen=True)
class ContentCheckpointEntry:
    """A stored checkpoint entry for a content-addressed stage output.

    When the output exceeds the inline threshold, ``output`` is ``None`` and
    ``output_blob_ref`` holds the ``quadkit-storage`` blob reference.
    """

    output: Any
    output_blob_ref: str | None
    completed_at: datetime
    stage_handler_version: str
    output_size_bytes: int
    metadata: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class ContentCheckpointStoreProtocol(Protocol):
    """Persistence contract for content-addressed checkpoint entries."""

    async def get(self, key: ContentCheckpointKey) -> ContentCheckpointEntry | None:
        """Retrieve a cached checkpoint entry, or ``None``."""

    async def set(
        self, key: ContentCheckpointKey, entry: ContentCheckpointEntry
    ) -> None:
        """Persist a checkpoint entry."""

    async def evict(self, key: ContentCheckpointKey) -> None:
        """Remove a checkpoint entry."""

    async def list_by_stage(
        self,
        stage_id: str,
        tenant_id: str | None = None,
        limit: int = 100,
    ) -> Sequence[ContentCheckpointKey]:
        """List checkpoint keys for a given stage, optionally filtered by tenant."""
