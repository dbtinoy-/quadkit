"""Shared queue acknowledgement boundary for task producer APIs."""

from __future__ import annotations

from typing import TYPE_CHECKING

from quadkit.contracts.infra.tasks import TaskQueueError, TaskQueueOutcomeUnknownError
from quadkit.result import Err, Ok

if TYPE_CHECKING:
    from quadkit.contracts.infra.tasks import TaskQueueProtocol
    from quadkit.tasks.models.job import JobProtocol


async def enqueue_accepted_id(queue: TaskQueueProtocol, job: JobProtocol) -> str:
    """Return the queue-assigned ID, or raise without acknowledging an unknown outcome.

    The boundary sorts three facts apart, because a caller that has already
    committed work acts differently on each:

    * a typed ``TaskQueueError`` -- returned as ``Err`` *or* raised by the
      backend before accepting -- is a rejection: no job exists, so it is
      re-raised unchanged;
    * anything else raised while the queue was working (a broker exception, a
      dropped response) means the job may have been accepted, so it raises
      :class:`TaskQueueOutcomeUnknownError`;
    * anything else returned (a non-``TaskQueueError`` ``Err``, a malformed or
      missing acknowledgement, a non-``Result``) is likewise unknown.

    Cancellation propagates untouched.
    """
    outcome: object
    try:
        outcome = await queue.enqueue(job)
    except TaskQueueOutcomeUnknownError:
        raise
    except TaskQueueError:
        # The backend refused the job; the caller may say "nothing was queued".
        raise
    except Exception:  # noqa: BLE001 -- queue may have accepted before failing
        raise TaskQueueOutcomeUnknownError("Queue submission outcome is unknown") from None

    if isinstance(outcome, Err):
        error = outcome.unwrap_err()
        if not isinstance(error, TaskQueueError):
            raise TaskQueueOutcomeUnknownError("Queue submission outcome is unknown")
        raise error
    if isinstance(outcome, Ok):
        value = outcome.unwrap()
        if not isinstance(value, str) or not value.strip():
            raise TaskQueueOutcomeUnknownError(
                "Invalid queue acknowledgement: the submission outcome is unknown"
            )
        return value
    raise TaskQueueOutcomeUnknownError(
        "Invalid queue acknowledgement: the submission outcome is unknown"
    )
