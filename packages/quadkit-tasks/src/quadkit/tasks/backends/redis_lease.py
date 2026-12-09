"""Opt-in Redis lease queue with receipt-fenced settlement.

This low-level JSON queue is intentionally separate from TaskQueueProtocol and
TaskWorker. Only Redis queue transitions are fenced, not handler side effects.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID, uuid4

from quadkit.serialization.strict_json import strict_json_dumps, strict_json_loads
from quadkit.tasks.backends import _redis_lease_scripts as scripts
from quadkit.tasks.constants import DEFAULT_MAX_PAYLOAD_BYTES

__all__ = ["RedisLeaseDelivery", "RedisLeaseInspection", "RedisLeaseQueue"]

# Same bound every other task backend uses. Kept as a local name so the
# existing call sites read unchanged.
_MAX_BODY = DEFAULT_MAX_PAYLOAD_BYTES
_MAX_LEASE = 86_400_000


def _identifier(value: object, name: str, limit: int = 512) -> str:
    if type(value) is not str or not value.strip():
        raise ValueError(f"{name} must be a nonempty string")
    try:
        if len(value.encode("utf-8")) > limit:
            raise ValueError(f"{name} is too long")
    except UnicodeEncodeError:
        raise ValueError(f"{name} must be valid UTF-8") from None
    return value


def _lease(value: object) -> int:
    if type(value) is not int or not 1 <= value <= _MAX_LEASE:
        raise ValueError("lease_ms must be an integer between 1 and 86400000")
    return value


def _token(value: object) -> str:
    if type(value) is not UUID or value.int == 0:
        raise ValueError("receipt must be a nonzero UUID")
    return str(value)


def _decode(value: object) -> str:
    if type(value) is bytes:
        return value.decode("utf-8")
    if type(value) is str:
        return value
    raise ValueError("Invalid text")


@dataclass(frozen=True)
class RedisLeaseDelivery:
    """Detached payload and unique receipt for a single delivery attempt."""

    task_id: str
    receipt: UUID
    payload: dict[str, Any]
    deadline_ms: int


@dataclass(frozen=True)
class RedisLeaseInspection:
    """Point-in-time metadata; never a receipt, ownership or proof of effects."""

    state: Literal["pending", "in_flight", "expired"]
    payload: dict[str, Any]
    priority: int
    deadline_ms: int | None


class RedisLeaseQueue:
    """Single-Redis-primary JSON queue with server-clock expiry and receipts.

    ``client`` must be a conforming redis.asyncio client with EVAL permission.
    The caller owns its lifecycle; initialize only on a verified fresh namespace.
    """

    def __init__(self, client: Any, namespace: str, queue_id: UUID) -> None:
        namespace = _identifier(namespace, "namespace", 200)
        if "{" in namespace or "}" in namespace:
            raise ValueError("namespace must not contain Redis hash tag braces")
        if type(queue_id) is not UUID or queue_id.int == 0:
            raise ValueError("queue_id must be a nonzero UUID")
        if not callable(getattr(client, "eval", None)):
            raise TypeError("Redis eval capability is required")
        self._client = client
        prefix = f"{{quadkit-lease:{namespace}}}:v1"
        self._keys = tuple(
            f"{prefix}:{suffix}"
            for suffix in (
                "pending",
                "payload",
                "receipt",
                "deadline",
                "priority",
                "sequence",
                "identity",
            )
        )
        self._identity = f"quadkit.redis-lease-queue.v1:{queue_id}"

    async def _eval(self, script: str, *args: object) -> Any:
        def check_cancellation() -> None:
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise asyncio.CancelledError

        check_cancellation()
        try:
            result = await self._client.eval(
                script, len(self._keys), *self._keys, self._identity, *args
            )
            check_cancellation()
            return result
        except Exception:  # noqa: BLE001 — errors may include data and follow writes
            check_cancellation()
            raise RuntimeError(
                "Redis lease queue operation failed; outcome unknown"
            ) from None

    async def initialize(self, *, create_if_missing: bool = True) -> bool:
        """Create fresh state or attach; existing-only mode never creates keys.

        Attaching checks the identity, observed key types/TTLs and sequence,
        not completeness, physical Redis identity or past effects.
        """
        if type(create_if_missing) is not bool:
            raise TypeError("create_if_missing must be a bool")
        result = await self._eval(
            scripts.INITIALIZE if create_if_missing else scripts.CHECK_EXISTING
        )
        if (
            type(result) is not int
            or result not in (0, 1)
            or (not create_if_missing and result != 0)
        ):
            raise RuntimeError("Invalid lease queue acknowledgement; outcome unknown")
        return result == 1

    async def enqueue(
        self, task_id: str, payload: dict[str, Any], *, priority: int = 0
    ) -> bool:
        """Insert one unique pending ID; false means the ID is already present."""
        task_id = _identifier(task_id, "task_id")
        if type(priority) is not int or not 0 <= priority <= 255:
            raise ValueError("priority must be an integer from 0 to 255")
        if type(payload) is not dict:
            raise ValueError("payload must be a JSON object")
        try:
            body = strict_json_dumps(payload)
            if len(body.encode("utf-8")) > _MAX_BODY:
                raise ValueError("payload too large")
        except Exception:  # noqa: BLE001 — payload may contain private data
            raise ValueError("Invalid or oversized task payload") from None
        result = await self._eval(scripts.ENQUEUE, task_id, body, priority)
        if type(result) is not int or result not in (0, 1):
            raise RuntimeError("Invalid lease queue acknowledgement; outcome unknown")
        return result == 1

    async def claim(self, *, lease_ms: int) -> RedisLeaseDelivery | None:
        """Claim an expired delivery first, otherwise a pending one, using a fresh receipt."""
        duration = _lease(lease_ms)
        receipt = uuid4()
        result = await self._eval(scripts.CLAIM, str(receipt), duration)
        if result is None:
            return None
        try:
            if type(result) not in (list, tuple) or len(result) != 3:
                raise ValueError("Invalid delivery")
            task_id = _identifier(_decode(result[0]), "task_id")
            raw = _decode(result[1])
            if len(raw.encode("utf-8")) > _MAX_BODY:
                raise ValueError("oversized")
            payload = strict_json_loads(raw)
            if (
                type(payload) is not dict
                or type(result[2]) is not int
                or result[2] <= 0
            ):
                raise ValueError("Invalid delivery")
            return RedisLeaseDelivery(task_id, receipt, payload, result[2])
        except Exception:  # noqa: BLE001 — invalid content may contain secrets; claim may have happened
            raise RuntimeError(
                "Invalid lease queue delivery; outcome unknown"
            ) from None

    async def inspect(self, task_id: str) -> RedisLeaseInspection | None:
        """Read one ID atomically; an absent or observed item can change immediately."""
        result = await self._eval(scripts.INSPECT, _identifier(task_id, "task_id"))
        try:
            if type(result) not in (list, tuple) or not result:
                raise ValueError("Invalid inspection")
            status = result[0]
            if type(status) is not int or status not in (0, 1, 2, 3):
                raise ValueError("Invalid inspection")
            if status == 0:
                if len(result) != 1:
                    raise ValueError("Invalid inspection")
                return None
            if len(result) != (3 if status == 1 else 5):
                raise ValueError("Invalid inspection")
            raw = _decode(result[1])
            if len(raw.encode("utf-8")) > _MAX_BODY:
                raise ValueError("oversized")
            payload = strict_json_loads(raw)
            priority_raw = _decode(result[2])
            if (
                type(payload) is not dict
                or not priority_raw.isascii()
                or not priority_raw.isdecimal()
                or len(priority_raw) > 3
                or int(priority_raw) > 255
            ):
                raise ValueError("Invalid inspection")
            deadline = None
            if status != 1:
                deadline = result[3]
                if type(deadline) is not int or not 1 <= deadline <= 9007199254740991:
                    raise ValueError("Invalid inspection")
                raw_receipt = _decode(result[4])
                receipt = UUID(raw_receipt)
                if receipt.version != 4 or str(receipt) != raw_receipt:
                    raise ValueError("Invalid inspection")
            state: Literal["pending", "in_flight", "expired"] = (
                "pending" if status == 1 else "in_flight" if status == 2 else "expired"
            )
            return RedisLeaseInspection(state, payload, int(priority_raw), deadline)
        except Exception:  # noqa: BLE001 — malformed payload may contain private data
            raise RuntimeError("Invalid lease queue inspection") from None

    async def ack(self, task_id: str, receipt: UUID) -> bool:
        """Remove an unexpired delivery only if its receipt still matches."""
        return await self._settle(scripts.ACK, task_id, receipt)

    async def release(self, task_id: str, receipt: UUID) -> bool:
        """Return an unexpired delivery to pending behind equal-priority jobs."""
        return await self._settle(scripts.RELEASE, task_id, receipt)

    async def _settle(self, script: str, task_id: str, receipt: UUID) -> bool:
        result = await self._eval(
            script, _identifier(task_id, "task_id"), _token(receipt)
        )
        if type(result) is not int or result not in (0, 1):
            raise RuntimeError("Invalid lease queue acknowledgement; outcome unknown")
        return result == 1

    async def renew(self, task_id: str, receipt: UUID, *, lease_ms: int) -> int | None:
        """Replace an unexpired lease deadline with server-now plus lease_ms."""
        result = await self._eval(
            scripts.RENEW,
            _identifier(task_id, "task_id"),
            _token(receipt),
            _lease(lease_ms),
        )
        if type(result) is not int or result < 0:
            raise RuntimeError("Invalid lease queue acknowledgement; outcome unknown")
        return result or None
