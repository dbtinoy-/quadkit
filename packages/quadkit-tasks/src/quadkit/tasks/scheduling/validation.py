"""Validation for scheduled definitions at admission and restore boundaries."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

from quadkit.tasks.scheduling.cron import CronExpression
from quadkit.tasks.scheduling.templates import JobTemplateProtocol
from quadkit.tasks.types import Priority

if TYPE_CHECKING:
    from quadkit.tasks.scheduling.scheduler import ScheduledJob


def validate_template(template: JobTemplateProtocol) -> None:
    """Reject templates that cannot form a structurally valid scheduled job."""
    if not isinstance(template, JobTemplateProtocol):
        raise TypeError("Invalid scheduled job template")
    if type(template.name) is not str or not template.name.strip():
        raise ValueError("Invalid scheduled task name")
    if type(template.args) is not tuple or type(template.kwargs) is not dict:
        raise ValueError("Invalid scheduled task arguments")
    if any(type(key) is not str for key in template.kwargs):
        raise ValueError("Invalid scheduled task argument keys")
    if type(template.priority) is not int and not isinstance(
        template.priority, Priority
    ):
        raise ValueError("Invalid scheduled task priority")
    if type(template.max_retries) is not int or template.max_retries < 0:
        raise ValueError("Invalid scheduled task retry count")
    if template.timeout is not None:
        if type(template.timeout) not in (int, float):
            raise ValueError("Invalid scheduled task timeout")
        try:
            valid = math.isfinite(template.timeout) and template.timeout > 0
        except OverflowError:
            valid = False
        if not valid:
            raise ValueError("Invalid scheduled task timeout")
    if not isinstance(template.depends_on, list):
        raise TypeError("Dependencies must be a list of nonempty job IDs")
    if any(not isinstance(dep, str) or not dep.strip() for dep in template.depends_on):
        raise ValueError("Dependencies must be a list of nonempty job IDs")


def validate_schedule(job: Any) -> ScheduledJob:
    """Validate a job before persisting or publishing a restored entry."""
    from quadkit.tasks.scheduling.scheduler import ScheduledJob

    if not isinstance(job, ScheduledJob):
        raise TypeError("Invalid scheduled job")
    validate_template(job.job_template)
    if type(job.cron_expression) is not str or not job.cron_expression.strip():
        raise ValueError("Invalid scheduled cron expression")
    CronExpression(job.cron_expression)
    if type(job.enabled) is not bool:
        raise ValueError("Invalid scheduled job enabled state")
    if type(job.next_run) not in (int, float):
        raise ValueError("Invalid scheduled job next run")
    try:
        valid = math.isfinite(job.next_run)
    except OverflowError:
        valid = False
    if not valid:
        raise ValueError("Invalid scheduled job next run")
    return job
