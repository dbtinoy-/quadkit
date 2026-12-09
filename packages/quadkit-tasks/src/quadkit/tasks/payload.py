"""Payload size guard shared by every task backend.

A queue is a bounded control channel, not a data store. Every backend pays for
a large payload somewhere:

* the memory backend keeps it in the process heap until it is dequeued;
* Redis stores it in a hash that is read back on every claim;
* RabbitMQ refuses a message over ``max_message_size``, after the producer
  committed the work and with an error that says nothing about the payload;
  (``frame_max``, the setting whose name suggests a payload bound, does *not*
  cap message size -- a message is split across frames; only individually
  oversized content headers hit it. The payload bound is ``max_message_size``,
  16 MiB by default.)
* Postgres writes it to a ``jsonb`` column that is read on every poll.

In all four cases the failure lands on the wrong side of the transaction: the
producer has already decided the work exists. Checking the serialized size at
enqueue turns that into a synchronous, typed rejection while the caller can
still do something about it -- typically storing the artefact in object storage
and enqueuing a reference.

The limit is expressed in **serialized** bytes because that is what the backend
actually moves, and because a job whose live object graph is small can still
serialize large (or the reverse). ``quadkit.serialization.dumps`` is the same
encoder the JSON backends use, so the measurement matches the transport.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from quadkit.serialization import dumps
from quadkit.tasks.constants import DEFAULT_MAX_PAYLOAD_BYTES
from quadkit.tasks.exceptions import TaskValidationError

if TYPE_CHECKING:
    from quadkit.tasks.models.job import JobProtocol

__all__ = ["measure_payload", "validate_payload_size"]


def measure_payload(job: JobProtocol) -> int:
    """Return the serialized size of *job* in bytes.

    Uses the job's own ``to_dict`` when it has one -- that is the representation
    the backend will store -- and falls back to the object's ``__dict__`` for a
    structural job. A job that cannot be serialized at all raises
    :class:`TaskValidationError` rather than being measured as zero: a payload
    that cannot be encoded cannot be enqueued either, and the caller should
    learn that here.

    Args:
        job: The job about to be enqueued.

    Returns:
        Size in bytes of the JSON encoding the backend will move.

    Raises:
        TaskValidationError: When the payload cannot be serialized.
    """
    to_dict = getattr(job, "to_dict", None)
    try:
        payload: Any = to_dict() if callable(to_dict) else getattr(job, "__dict__", {})
        return len(dumps(payload))
    except Exception as exc:  # noqa: BLE001 — any encoder failure is a payload problem
        raise TaskValidationError(
            f"Task payload is not serializable ({type(exc).__name__})"
        ) from None


def validate_payload_size(
    job: JobProtocol, max_bytes: int = DEFAULT_MAX_PAYLOAD_BYTES
) -> None:
    """Refuse a job whose serialized payload exceeds *max_bytes*.

    Args:
        job: The job about to be enqueued.
        max_bytes: Limit in bytes; the default is one mebibyte.

    Raises:
        TaskValidationError: When the payload is larger than *max_bytes* or
            cannot be serialized.
    """
    size = measure_payload(job)
    if size > max_bytes:
        raise TaskValidationError(
            f"Task payload is {size} bytes, over the {max_bytes}-byte limit. "
            "Store large artefacts in object storage and enqueue a reference "
            "instead of the artefact itself."
        )
