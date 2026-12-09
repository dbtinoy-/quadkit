"""Durable scheduler state persistence for :class:`~quadkit.tasks.scheduling.scheduler.TaskScheduler`.

Provides the :class:`SchedulerStore` protocol and two backends:

* :class:`InMemorySchedulerStore` — non-durable, stores detached copies (testing).
* :class:`DatabaseSchedulerStore` — persists job definitions and next-run times to a
  relational database via :class:`~quadkit.contracts.data.DatabaseProviderProtocol`.

The store does not coordinate scheduler instances or atomically couple queue
acceptance to the next-run update. Deploy a single active scheduler, or use
external leader coordination and reload state on takeover. A lease without
fencing and an enqueue/store crash window can still produce duplicate work.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime
import math
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from quadkit.contracts.data import QueryResult
from quadkit.contracts.data.sql.database import provider_dialect
from quadkit.logging import get_logger
from quadkit.serialization.strict_json import strict_json_dumps, strict_json_loads
from quadkit.tasks.dialect import translate_placeholders
from quadkit.tasks.scheduling.templates import JobTemplateProtocol
from quadkit.tasks.scheduling.validation import validate_schedule, validate_template

if TYPE_CHECKING:
    from quadkit.contracts.data import DatabaseProviderProtocol
    from quadkit.tasks.scheduling.scheduler import ScheduledJob

logger = get_logger(__name__)

_CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS scheduled_jobs (
    job_id          TEXT      NOT NULL PRIMARY KEY,
    cron_expression TEXT      NOT NULL,
    next_run        DOUBLE PRECISION NOT NULL,
    enabled         INTEGER   NOT NULL DEFAULT 1,
    template_json   TEXT      NOT NULL,
    created_at      TIMESTAMP NOT NULL,
    updated_at      TIMESTAMP NOT NULL
)
"""

_UPSERT_SQL = (
    "INSERT INTO scheduled_jobs "
    "(job_id, cron_expression, next_run, enabled, template_json, created_at, updated_at) "
    "VALUES (?, ?, ?, ?, ?, ?, ?) "
    "ON CONFLICT (job_id) DO UPDATE SET "
    "cron_expression = excluded.cron_expression, "
    "next_run = excluded.next_run, "
    "enabled = excluded.enabled, "
    "template_json = excluded.template_json, "
    "updated_at = excluded.updated_at"
)

_GET_ALL_SQL = (
    "SELECT job_id, cron_expression, next_run, enabled, template_json "
    "FROM scheduled_jobs"
)

_UPDATE_NEXT_RUN_SQL = (
    "UPDATE scheduled_jobs SET next_run = ?, updated_at = ? WHERE job_id = ?"
)

_DELETE_SQL = "DELETE FROM scheduled_jobs WHERE job_id = ?"

__all__ = [
    "DatabaseSchedulerStore",
    "InMemorySchedulerStore",
    "SchedulerStore",
]


@runtime_checkable
class SchedulerStore(Protocol):
    """Protocol for persisting :class:`~quadkit.tasks.scheduling.scheduler.ScheduledJob` definitions.

    Implementations must support save, load, update, and delete operations.
    All methods are async.
    """

    async def save_job(self, job_id: str, job: ScheduledJob) -> None:
        """Persist (or overwrite) a scheduled job definition.

        Args:
            job_id: Unique identifier for this scheduled job.
            job: The ScheduledJob instance to persist.
        """
        ...

    async def load_jobs(self) -> dict[str, ScheduledJob]:
        """Load all persisted job definitions.

        Returns:
            Mapping of job_id to ScheduledJob for all stored jobs.
        """
        ...

    async def update_next_run(self, job_id: str, next_run: float) -> None:
        """Update the next-run timestamp for a scheduled job.

        Called after queue acceptance to advance the schedule; acceptance does
        not imply successful execution.

        Args:
            job_id: Unique identifier for the scheduled job.
            next_run: Unix timestamp of the next execution.
        """
        ...

    async def delete_job(self, job_id: str) -> None:
        """Remove a scheduled job from the store.

        Args:
            job_id: Unique identifier for the scheduled job to remove.
        """
        ...


# ---------------------------------------------------------------------------
# Implementations
# ---------------------------------------------------------------------------


class InMemorySchedulerStore:
    """Non-durable :class:`SchedulerStore` backed by an in-memory dict.

    Useful for testing. State is lost when the process exits. Saved and loaded
    definitions are deep-copied; template values must support deep copying.
    """

    def __init__(self) -> None:
        """Create a new in-memory scheduler store."""
        self._jobs: dict[str, ScheduledJob] = {}

    async def save_job(self, job_id: str, job: ScheduledJob) -> None:
        """Store a scheduled job in memory.

        Args:
            job_id: Unique identifier for this scheduled job.
            job: The ScheduledJob to store.
        """
        self._jobs[job_id] = deepcopy(job)

    async def load_jobs(self) -> dict[str, ScheduledJob]:
        """Return all stored jobs.

        Returns:
            Detached copies of the internal job definitions.
        """
        return deepcopy(self._jobs)

    async def update_next_run(self, job_id: str, next_run: float) -> None:
        """Update the next-run timestamp in memory.

        Args:
            job_id: Unique identifier for the scheduled job.
            next_run: Unix timestamp of the next execution.
        """
        job = self._jobs.get(job_id)
        if job is not None:
            job.next_run = next_run

    async def delete_job(self, job_id: str) -> None:
        """Remove a job from memory.

        Args:
            job_id: Unique identifier for the scheduled job to remove.
        """
        self._jobs.pop(job_id, None)


def _template_to_json(template: JobTemplateProtocol) -> str:
    """Encode a template without implicit conversion of nested values."""
    validate_template(template)
    return strict_json_dumps(
        {
            "name": template.name,
            "args": list(template.args),
            "kwargs": template.kwargs,
            "priority": int(template.priority),
            "max_retries": template.max_retries,
            "timeout": template.timeout,
            "depends_on": template.depends_on,
        }
    )


def _template_from_json(template_json: str) -> JobTemplateProtocol:
    """Decode and validate a durable template."""
    data = strict_json_loads(template_json)
    if type(data) is not dict or type(data.get("args", [])) is not list:
        raise ValueError("Invalid scheduled task template")
    data["args"] = tuple(data.get("args", []))
    template = JobTemplateProtocol(**data)
    validate_template(template)
    return template


def _validate_job_id(job_id: object) -> None:
    if not isinstance(job_id, str) or not job_id.strip():
        raise ValueError("Scheduled job ID must be a nonempty string")


class DatabaseSchedulerStore:
    """Durable :class:`SchedulerStore` backed by a relational database.

    Persists scheduled job definitions (cron expression, template, next-run time)
    to a ``scheduled_jobs`` table created lazily on first access.

    Note:
        This store does not elect a leader or fence stale schedulers. An
        external single-leader mechanism must cover the whole scheduling loop,
        and a new leader must reload persisted state. Queue acceptance and
        next-run updates are separate operations, so duplicates remain possible.

    Args:
        db: Database provider resolved from the DI container.
    """

    def __init__(self, db: DatabaseProviderProtocol) -> None:
        """Create a database-backed scheduler store.

        Args:
            db: Database provider from the DI container.
        """
        self._db = db
        self._initialised = False

    @staticmethod
    def _log(message: str, **fields: object) -> None:
        try:
            logger.debug(message, **fields)
        except Exception:  # noqa: BLE001, S110 — logging is observational only
            pass

    def _sql(self, sql: str) -> str:
        """Translate ``?`` placeholders to the provider dialect style."""
        dialect = provider_dialect(self._db)
        if dialect not in ("sqlite", "postgres", "postgresql"):
            raise RuntimeError("Unsupported scheduler database dialect")
        return translate_placeholders(sql, dialect)

    @staticmethod
    def _require_success(
        result: QueryResult,
        *,
        counts: tuple[int, ...] | None = None,
        read: bool = False,
    ) -> None:
        """Reject malformed and failed results without exposing driver messages."""
        if (
            not isinstance(result, QueryResult)
            or result.success is not True
            or not isinstance(result.rows, list)
            or type(result.row_count) is not int
            or (
                read
                and (
                    result.row_count != len(result.rows)
                    or any(not isinstance(row, dict) for row in result.rows)
                )
            )
            or (not read and bool(result.rows))
            or (counts is not None and result.row_count not in counts)
        ):
            raise RuntimeError("Scheduler database operation failed")

    async def _ensure_table(self) -> None:
        """Create the scheduled_jobs table if it does not yet exist."""
        if not self._initialised:
            result = await self._db.execute(self._sql(_CREATE_TABLE_SQL))
            self._require_success(result)
            if provider_dialect(self._db) in ("postgres", "postgresql"):
                schema = await self._db.execute_query(
                    "SELECT format_type(atttypid, atttypmod) AS column_type "
                    "FROM pg_attribute WHERE attrelid = 'scheduled_jobs'::regclass "
                    "AND attname = 'next_run' AND attnum > 0 AND NOT attisdropped"
                )
                self._require_success(schema, read=True)
                if (
                    len(schema.rows) != 1
                    or schema.rows[0].get("column_type") != "double precision"
                ):
                    raise RuntimeError(
                        "PostgreSQL scheduled_jobs.next_run must use double precision"
                    )
            self._initialised = True

    async def save_job(self, job_id: str, job: ScheduledJob) -> None:
        """Upsert a scheduled job definition to the database.

        Args:
            job_id: Unique identifier for this scheduled job.
            job: The ScheduledJob to persist.
        """
        _validate_job_id(job_id)
        try:
            snapshot = validate_schedule(deepcopy(job))
            template_json = _template_to_json(snapshot.job_template)
        except Exception:  # noqa: BLE001 — user data and copy hooks may be sensitive
            raise ValueError("Invalid scheduled job for persistence") from None
        # Prepare the entire write before the first database await.
        now = datetime.now(UTC).replace(tzinfo=None)
        params = [
            job_id,
            snapshot.cron_expression,
            snapshot.next_run,
            int(snapshot.enabled),
            template_json,
            now,
            now,
        ]
        await self._ensure_table()
        result = await self._db.execute(self._sql(_UPSERT_SQL), params)
        self._require_success(result, counts=(1,))
        self._log("scheduler.job_saved")

    async def load_jobs(self) -> dict[str, ScheduledJob]:
        """Load all scheduled jobs from the database.

        Returns:
            Mapping of job_id to ScheduledJob for all persisted jobs.
        """
        await self._ensure_table()
        # Import here to avoid a circular import at module level.
        from quadkit.tasks.scheduling.scheduler import ScheduledJob

        query_result = await self._db.execute_query(self._sql(_GET_ALL_SQL))
        self._require_success(query_result, read=True)
        jobs: dict[str, ScheduledJob] = {}
        try:
            for row in query_result.rows:
                job_id = row["job_id"]
                _validate_job_id(job_id)
                if (
                    job_id in jobs
                    or type(row["enabled"]) is not int
                    or row["enabled"] not in (0, 1)
                ):
                    raise ValueError("Invalid scheduled job row")
                template = _template_from_json(row["template_json"])
                job = ScheduledJob(
                    job_template=template,
                    cron_expression=row["cron_expression"],
                    next_run=row["next_run"],
                    enabled=bool(row["enabled"]),
                )
                jobs[job_id] = validate_schedule(job)
        except Exception:  # noqa: BLE001 — malformed database rows can contain private data
            raise ValueError("Invalid persisted scheduler record") from None
        self._log("scheduler.jobs_loaded", count=len(jobs))
        return jobs

    async def update_next_run(self, job_id: str, next_run: float) -> None:
        """Update the next-run timestamp for a scheduled job in the database.

        Args:
            job_id: Unique identifier for the scheduled job.
            next_run: Unix timestamp of the next execution.
        """
        _validate_job_id(job_id)
        if type(next_run) not in (int, float):
            raise ValueError("Invalid scheduled job next run")
        try:
            valid_next_run = math.isfinite(next_run)
        except OverflowError:
            valid_next_run = False
        if not valid_next_run:
            raise ValueError("Invalid scheduled job next run")
        await self._ensure_table()
        result = await self._db.execute(
            self._sql(_UPDATE_NEXT_RUN_SQL),
            [next_run, datetime.now(UTC).replace(tzinfo=None), job_id],
        )
        self._require_success(result, counts=(1,))
        self._log("scheduler.next_run_updated", next_run=next_run)

    async def delete_job(self, job_id: str) -> None:
        """Remove a scheduled job from the database.

        Args:
            job_id: Unique identifier for the scheduled job to remove.
        """
        _validate_job_id(job_id)
        await self._ensure_table()
        result = await self._db.execute(self._sql(_DELETE_SQL), [job_id])
        self._require_success(result, counts=(0, 1))
        self._log("scheduler.job_deleted")
