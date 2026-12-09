"""Dead-letter handling for failed task jobs."""

from __future__ import annotations

import inspect
from typing import Any

from quadkit.contracts.infra.tasks import TaskQueueError
from quadkit.tasks.models.job import JobProtocol
from quadkit.tasks.safe_errors import safe_failure_message

__all__ = ["send_to_dlq"]


async def send_to_dlq(
    dlq: Any,
    job: JobProtocol,
    error_msg: str,
    *,
    logger_instance: Any,
) -> None:
    """Store a failure in the configured DLQ before reporting success.

    Both synchronous and asynchronous ``add`` implementations must return
    ``None`` on success. Exceptions or other results report an unknown storage
    outcome; cancellation propagates. The main task queue is not a DLQ.
    """
    safe_error = safe_failure_message(error_msg)
    try:
        outcome = dlq.add(job=job, error=safe_error, attempt_count=job.retry_count)
        if inspect.isawaitable(outcome):
            outcome = await outcome
        if outcome is not None:
            raise TypeError("Invalid dead-letter storage acknowledgement")
    except Exception:  # noqa: BLE001 — write might have succeeded before failure
        raise TaskQueueError("Dead-letter storage outcome is unknown") from None
    logger_instance.info("worker_job_added_to_dlq")
    # There is deliberately no "no DLQ configured" fallback here. Base
    # re-enqueued the failure as `dlq:<name>` when the injected DLQ was None,
    # but that path needs the task queue passed in, and `dlq` is not optional
    # on this side: the worker always holds a DeadLetterQueue (an in-memory one
    # by default). Re-enqueueing a terminal failure onto the main queue also
    # contradicts the settlement policy -- the delivery has just been acked.
    # A missing DLQ is a deployment concern, recorded in the durability note.
