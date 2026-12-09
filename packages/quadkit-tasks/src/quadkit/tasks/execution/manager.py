"""Best-effort task submission deduplication and record management."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
import hashlib
import hmac
import json  # noqa: TID251 — canonical keys must not depend on the JSON backend
import math
from typing import Any, cast
import uuid

from quadkit.contracts.core.idempotency import IdempotencyStoreProtocol
from quadkit.contracts.exceptions import IdempotencyConflictError, IdempotencyStoreError
from quadkit.contracts.infra.tasks import (
    IdempotencyManagerProtocol,
    IdempotencyResult,
    IdempotencyResultStatus,
    IdempotentTaskManagerProtocol,
    TaskQueueError,
    TaskQueueOutcomeUnknownError,
    TaskQueueProtocol,
)
from quadkit.di.decorators import inject
from quadkit.logging import get_logger
from quadkit.result import Result
from quadkit.tasks.models.job import JobProtocol

logger = get_logger(__name__)
_RECORD_FORMAT = "quadkit.tasks.idempotency.record.v2"
_KEY_PREFIX = "idempotency:task:v2:"


def _validate_json(value: Any, active: set[int], depth: int = 0) -> None:
    if depth > 64:
        raise ValueError("Task parameters are nested too deeply")
    if value is None or type(value) in (bool, int, str):
        return
    if isinstance(value, Enum) and isinstance(value, str):
        return
    if type(value) is float:
        if math.isfinite(value):
            return
        raise ValueError("Task parameters must contain finite numbers")
    if type(value) not in (list, dict):
        raise ValueError("Task parameters must contain JSON values")
    identity = id(value)
    if identity in active:
        raise ValueError("Task parameters must not be cyclic")
    active.add(identity)
    try:
        if isinstance(value, dict):
            if any(type(key) is not str for key in value):
                raise ValueError("Task parameter object keys must be strings")
            children = value.values()
        else:
            children = value
        for child in children:
            _validate_json(child, active, depth + 1)
    finally:
        active.remove(identity)


def _canonical_params(params: dict[str, Any]) -> str:
    if type(params) is not dict:
        raise ValueError("Task parameters must be a JSON object")  # noqa: TRY004
    _validate_json(params, set())
    try:
        return json.dumps(
            params,
            sort_keys=True,
            ensure_ascii=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (ValueError, TypeError, RecursionError):
        raise ValueError("Invalid task parameters") from None


def _request_fingerprint(task_name: str, params: dict[str, Any]) -> str:
    if type(task_name) is not str or not task_name.strip() or len(task_name) > 1024:
        raise ValueError(
            "Task name must be a nonempty string of at most 1024 characters"
        )
    canonical = _canonical_params(params)
    name = json.dumps(task_name, ensure_ascii=True)
    raw = f'{{"format":"quadkit.tasks.request.v2","task":{name},"params":{canonical}}}'
    return hashlib.sha256(raw.encode("ascii")).hexdigest()


@inject
class IdempotencyManager(IdempotencyManagerProtocol):
    """Manages task idempotency keys.

    Stores submitted tasks and their results for best-effort duplicate detection.
    Operations are not conditional, transactional, or safe against stale writers.
    """

    def __init__(
        self,
        storage: IdempotencyStoreProtocol,
        ttl: int = 86400,  # 24 hours
    ) -> None:
        """Initialize idempotency manager.

        Args:
            storage: Storage backend for idempotency keys, resolved via DI.
            ttl: How long to keep idempotency records (seconds)
        """
        if type(ttl) is not int or ttl <= 0:
            raise ValueError("Idempotency TTL must be a positive integer")
        self._storage = storage
        self._ttl = ttl

    def generate_key(
        self,
        task_name: str,
        params: dict[str, Any],
        client_key: str | None = None,
    ) -> str:
        """Generate a versioned hash of the request or a caller-scoped client key.

        Args:
            task_name: Task name
            params: JSON-compatible task parameters
            client_key: Optional nonempty key including trusted tenant scope

        Returns:
            Idempotency key

        Example:
            >>> key = manager.generate_key(
            ...     "process_payment",
            ...     {"order_id": "123", "amount": 100}
            ... )
            >>> # Same params = same key
            >>> key2 = manager.generate_key(
            ...     "process_payment",
            ...     {"order_id": "123", "amount": 100}
            ... )
            >>> assert key == key2
        """
        fingerprint = _request_fingerprint(task_name, params)
        if client_key is not None:
            if (
                type(client_key) is not str
                or not client_key.strip()
                or len(client_key) > 512
            ):
                raise ValueError(
                    "Client key must be a nonempty string of at most 512 characters"
                )
            identity = ["quadkit.tasks.client-key.v2", client_key]
        else:
            identity = ["quadkit.tasks.derived-key.v2", fingerprint]
        raw = json.dumps(identity, ensure_ascii=True, separators=(",", ":"))
        return _KEY_PREFIX + hashlib.sha256(raw.encode("ascii")).hexdigest()

    async def _get_existing(self, idempotency_key: str) -> Any:
        """Fetch the stored record for a key, raising on storage failure.

        Args:
            idempotency_key: Idempotency key to look up.

        Returns:
            The stored record (any shape the store persists), or ``None``
            when the key is not present or expired.

        Raises:
            IdempotencyStoreError: If the store reports a lookup failure —
            a failed lookup is never treated as "no duplicate".
        """
        try:
            return await self._storage.get(idempotency_key)
        except Exception:  # noqa: BLE001 — external store boundary
            raise IdempotencyStoreError("Idempotency store lookup failed") from None

    async def _set_record(self, key: str, record: dict[str, Any]) -> None:
        try:
            outcome: Any = await cast("Any", self._storage).set(
                key, record, ttl=float(self._ttl)
            )
        except Exception:  # noqa: BLE001 — external store boundary; outcome may be unknown
            raise IdempotencyStoreError(
                "Idempotency store write outcome is unknown"
            ) from None
        if outcome is not None:
            raise IdempotencyStoreError("Idempotency store write outcome is unknown")

    @staticmethod
    def _parse_record(existing: Any, key: str) -> IdempotencyResult:
        try:
            if not isinstance(existing, dict):
                raise TypeError("Invalid record")
            task_id = existing["task_id"]
            record_key = existing["idempotency_key"]
            fingerprint = existing["fingerprint"]
            if (
                existing["format"] != _RECORD_FORMAT
                or type(fingerprint) is not str
                or len(fingerprint) != 64
                or any(c not in "0123456789abcdef" for c in fingerprint)
            ):
                raise ValueError("Invalid record")
            if not isinstance(task_id, str) or not task_id.strip() or record_key != key:
                raise ValueError("Invalid record")
            status = IdempotencyResultStatus(existing["status"])
            created_at = datetime.fromisoformat(existing["created_at"])
        except (KeyError, TypeError, ValueError):
            raise IdempotencyStoreError("Invalid idempotency record") from None
        return IdempotencyResult(
            task_id=task_id,
            idempotency_key=record_key,
            status=status,
            created_at=created_at,
            result=existing.get("result"),
        )

    async def check_duplicate(
        self,
        idempotency_key: str,
        *,
        task_name: str | None = None,
        params: dict[str, Any] | None = None,
    ) -> IdempotencyResult | None:
        """Return a validated record, rejecting reuse for a different request."""
        if (task_name is None) != (params is None):
            raise ValueError("Task name and parameters must be supplied together")
        fingerprint = (
            _request_fingerprint(task_name, params)
            if task_name is not None and params is not None
            else None
        )
        existing = await self._get_existing(idempotency_key)
        if existing is None:
            return None
        record = self._parse_record(existing, idempotency_key)
        if fingerprint is not None and not hmac.compare_digest(
            existing["fingerprint"], fingerprint
        ):
            raise IdempotencyConflictError(
                "Idempotency key reused with a different task request"
            )
        logger.info("task.duplicate_detected")
        return record

    async def record_submission(
        self,
        idempotency_key: str,
        task_id: str,
        task_name: str,
        params: dict[str, Any],
    ) -> None:
        """Record task submission.

        Args:
            idempotency_key: Idempotency key
            task_id: Task ID
            task_name: Task name
            params: Task parameters
        """
        fingerprint = _request_fingerprint(task_name, params)
        record = {
            "format": _RECORD_FORMAT,
            "fingerprint": fingerprint,
            "task_id": task_id,
            "idempotency_key": idempotency_key,
            "status": "submitted",
            "created_at": datetime.now(UTC).isoformat(),
            "result": None,
        }

        # Store with TTL
        await self._set_record(idempotency_key, record)

        logger.debug("task.submission_recorded")

    async def record_completion(
        self,
        idempotency_key: str,
        result: Any,
    ) -> None:
        """Record task completion result.

        Args:
            idempotency_key: Idempotency key
            result: Task result

        Raises:
            IdempotencyStoreError: If the idempotency store lookup fails.
        """
        existing = await self._get_existing(idempotency_key)
        if existing is None:
            raise IdempotencyStoreError(
                "Missing idempotency record; task outcome is unknown"
            )
        self._parse_record(existing, idempotency_key)
        updated = existing.copy()
        updated["status"] = "completed"
        updated["result"] = result
        updated["completed_at"] = datetime.now(UTC).isoformat()
        await self._set_record(idempotency_key, updated)
        logger.debug("task.completion_recorded")


@dataclass
class _SubmissionLock:
    lock: asyncio.Lock
    users: int = 0


@inject
class IdempotentTaskManager(IdempotentTaskManagerProtocol):
    """Best-effort submission deduplication within this instance and event loop.

    Neither queue submission nor completion updates are transactional with the
    store. Multiple instances, process failures and expiry can duplicate work.
    """

    def __init__(
        self,
        queue_client: TaskQueueProtocol,
        idempotency_manager: IdempotencyManagerProtocol,
    ) -> None:
        """Initialize task manager.

        Args:
            queue_client: Task queue client
            idempotency_manager: Idempotency manager
        """
        self._queue = queue_client
        self._idempotency = idempotency_manager
        self._submission_locks: dict[str, _SubmissionLock] = {}

    @asynccontextmanager
    async def _submission_lock(self, key: str) -> AsyncIterator[None]:
        """Keep the lock alive until its last holder or waiter has exited."""
        entry = self._submission_locks.get(key)
        if entry is None:
            entry = _SubmissionLock(asyncio.Lock())
            self._submission_locks[key] = entry
        entry.users += 1
        try:
            async with entry.lock:
                yield
        finally:
            entry.users -= 1
            if entry.users == 0:
                del self._submission_locks[key]

    async def submit_task(
        self,
        task_name: str,
        params: dict[str, Any],
        idempotency_key: str | None = None,
    ) -> IdempotencyResult:
        """Submit a task with best-effort, instance-local deduplication.

        If a task with the same idempotency key was already submitted,
        returns the previous task result instead of creating a duplicate.

        Args:
            task_name: Task name
            params: Task parameters
            idempotency_key: Optional client-provided idempotency key

        Returns:
            Task result (new or duplicate)

        Example:
            >>> # First submission
            >>> result1 = await manager.submit_task(
            ...     "send_email",
            ...     {"to": "user@example.com", "subject": "Hello"}
            ... )
            >>> print(result1.status)  # "submitted"
            >>>
            >>> # Duplicate submission (same params)
            >>> result2 = await manager.submit_task(
            ...     "send_email",
            ...     {"to": "user@example.com", "subject": "Hello"}
            ... )
            >>> print(result2.status)  # original recorded status
            >>> assert result2.task_id == result1.task_id
        """
        # Detach from caller mutation before any await and use the same semantic
        # snapshot for keying, conflict checks, the queued job and the record.
        canonical = _canonical_params(params)
        stable_params: dict[str, Any] = json.loads(canonical)
        key = self._idempotency.generate_key(task_name, stable_params, idempotency_key)

        async with self._submission_lock(key):
            # Check for duplicate — inside the lock so no other coroutine can
            # slip through between check and record_submission.
            existing = await self._idempotency.check_duplicate(
                key, task_name=task_name, params=stable_params
            )

            if existing:
                logger.info("task.duplicate_submission")
                return existing

            # New task - generate ID and enqueue

            task_id = str(uuid.uuid4())

            # Create task
            task = JobProtocol(
                id=task_id,
                name=task_name,
                kwargs=json.loads(canonical),
            )

            # Enqueue task. A typed rejection means no job exists; anything
            # else means the backend may have accepted it before failing, which
            # is a different fact and must not be reported as a rejection.
            try:
                outcome = await self._queue.enqueue(task)
            except Exception as exc:  # noqa: BLE001 — may have accepted before failing
                if isinstance(exc, TaskQueueError):
                    raise
                raise TaskQueueOutcomeUnknownError(
                    "Queue submission outcome is unknown"
                ) from None
            if not isinstance(outcome, Result):
                raise TaskQueueOutcomeUnknownError(
                    "Invalid queue acknowledgement: the submission outcome is unknown"
                )
            if outcome.is_err():
                error = outcome.unwrap_err()
                if not isinstance(error, TaskQueueError):
                    raise TaskQueueOutcomeUnknownError(
                        "Queue submission outcome is unknown"
                    ) from None
                raise error
            queue_task_id = outcome.unwrap()
            if not isinstance(queue_task_id, str) or not queue_task_id.strip():
                raise TaskQueueOutcomeUnknownError(
                    "Invalid queue acknowledgement: the submission outcome is unknown"
                )

            # The queue may generate its own identifier (e.g. PostgreSQL).
            task_id = queue_task_id
            try:
                recorded: Any = await cast("Any", self._idempotency).record_submission(
                    idempotency_key=key,
                    task_id=task_id,
                    task_name=task_name,
                    params=stable_params,
                )
            except Exception:  # noqa: BLE001 — enqueue already happened
                raise IdempotencyStoreError(
                    "Unable to record submission; queue outcome is unknown"
                ) from None
            if recorded is not None:
                raise IdempotencyStoreError(
                    "Unable to record submission; queue outcome is unknown"
                )

            logger.info("task.submitted")

            return IdempotencyResult(
                task_id=task_id,
                idempotency_key=key,
                status=IdempotencyResultStatus.SUBMITTED,
                created_at=datetime.now(UTC),
            )

    async def complete_task(
        self,
        task_id: str,
        result: Any,
        idempotency_key: str,
    ) -> None:
        """Mark task as completed.

        Args:
            task_id: Task ID
            result: Task result
            idempotency_key: Idempotency key
        """
        await self._idempotency.record_completion(
            idempotency_key=idempotency_key,
            result=result,
        )

        logger.info("task.completed")


__all__ = ["IdempotencyManager", "IdempotencyResult", "IdempotentTaskManager"]
