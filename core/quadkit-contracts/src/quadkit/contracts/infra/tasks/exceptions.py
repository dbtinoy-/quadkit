"""Task queue error types.

These are the expected, recoverable failure types that task queue operations
can return as ``Err`` values inside ``Result[…, TaskQueueError]``.

Infrastructure failures (broker connection lost, authentication broken)
must still be raised as exceptions — do not wrap them in ``Result``.

Error hierarchy
---------------
::

    DomainError
    ├── TaskQueueError              Base for all expected, recoverable failures
    │   ├── QueueFullError          Queue has reached its capacity limit
    │   └── TaskNotFoundError       (defined in quadkit-tasks)
    └── TaskQueueOutcomeUnknownError     The submission may or may not have been accepted
"""

from __future__ import annotations

from quadkit.contracts.exceptions.domain import DomainError


class TaskQueueError(DomainError):
    """Base class for expected, recoverable task queue failures.

    All subtypes indicate situations the caller is expected to handle
    gracefully (e.g. retry later, notify the user, fall back). A caught
    ``TaskQueueError`` therefore *means* the queue refused the job.
    """

    _code: str = "QK_ERR_TASK_001"


class TaskQueueOutcomeUnknownError(DomainError):
    """The queue submission has no known outcome.

    Raised when a backend may have accepted the job before failing: a broker
    error after the write, a dropped response, or a malformed acknowledgement.
    It is deliberately **not** a ``TaskQueueError`` subclass, because the two
    mean opposite things to a caller that already committed work: a rejection
    means no job exists, whereas this means one may. Callers must report an
    unknown outcome rather than claiming the job was not queued.
    """

    _code: str = "QK_ERR_TASK_014"


__all__ = [
    "TaskQueueError",
    "TaskQueueOutcomeUnknownError",
]
