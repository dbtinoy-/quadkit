"""Opt-in Redis lease reservations for bounded instantaneous resource admission.

This is separate from ``ResourceUnitTracker`` and its persistence backends. It
is not a fence for external work: a holder can continue after its lease expires.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from hashlib import sha256
from typing import Any
from uuid import UUID

from quadkit.ai.governance.resource import _redis_reservation_scripts as scripts

__all__ = ["RedisReservation", "RedisReservationLedger", "RedisReservationUsage"]

_MAX_AMOUNT = 1_000_000_000
_MAX_LEASE_MS = 86_400_000
_MAX_RESERVATIONS = 1024
_MAX_TIMESTAMP = 2**53 - 1


def _uuid(value: object, *, receipt: bool = False) -> UUID:
    if type(value) is not UUID or value.int == 0 or (receipt and value.version != 4):
        raise ValueError(
            "Expected a nonzero UUID" + (" version 4 receipt" if receipt else "")
        )
    return value


def _amount(value: object, maximum: int) -> int:
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValueError("amount must be a positive integer within ledger capacity")
    return value


def _duration(value: object) -> int:
    if type(value) is not int or not 1 <= value <= _MAX_LEASE_MS:
        raise ValueError("lease_ms must be between 1 and 86400000")
    return value


def _text(value: object) -> str:
    if type(value) is not str or not value.strip():
        raise ValueError("namespace must be a nonempty UTF-8 string")
    try:
        if len(value.encode("utf-8")) > 512:
            raise ValueError("namespace is too long")
    except UnicodeEncodeError:
        raise ValueError("namespace must be valid UTF-8") from None
    return value


def _raise_if_cancelling() -> None:
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        raise asyncio.CancelledError


@dataclass(frozen=True)
class RedisReservation:
    """A live receipt for a specific ledger and quantity; not an effect fence."""

    ledger_id: UUID
    receipt_id: UUID
    amount: int
    deadline_ms: int


@dataclass(frozen=True)
class RedisReservationUsage:
    """Point-in-time Redis admission state, not a count of running effects."""

    used: int
    active: int
    capacity: int


class RedisReservationLedger:
    """Single-primary Redis reservation ledger with atomic admission.

    Initialize on a new, independently verified namespace. All users of that
    namespace must share the same ledger ID and capacity, and use fresh UUID4
    receipt IDs that are never reused, including after expiration or release.
    The caller owns the Redis client and must reconcile ambiguous operations.
    """

    def __init__(
        self, client: Any, namespace: str, ledger_id: UUID, capacity: int
    ) -> None:
        name = _text(namespace)
        self._ledger_id = _uuid(ledger_id)
        self._capacity = _amount(capacity, _MAX_AMOUNT)
        if not callable(getattr(client, "eval", None)):
            raise TypeError("An asynchronous Redis eval client is required")
        self._client = client
        self._key = (
            "quadkit:governance:reservations:v1:" + sha256(name.encode()).hexdigest()
        )
        self._identity = f"quadkit.reservations.v1:{ledger_id}:{capacity}"

    async def _eval(self, script: str, *args: object) -> Any:
        _raise_if_cancelling()
        try:
            reply = await self._client.eval(script, 1, self._key, self._identity, *args)
            _raise_if_cancelling()
            return reply
        except Exception:  # noqa: BLE001 — driver errors may contain keys and follow writes
            _raise_if_cancelling()
            raise RuntimeError(
                "Redis reservation operation failed; outcome unknown"
            ) from None

    def _receipt(self, receipt: object) -> RedisReservation:
        if (
            type(receipt) is not RedisReservation
            or receipt.ledger_id != self._ledger_id
        ):
            raise ValueError("receipt must belong to this ledger")
        _uuid(receipt.receipt_id, receipt=True)
        _amount(receipt.amount, self._capacity)
        if (
            type(receipt.deadline_ms) is not int
            or not 1 <= receipt.deadline_ms <= _MAX_TIMESTAMP
        ):
            raise ValueError("Invalid receipt deadline")
        return receipt

    async def initialize(self, *, create_if_missing: bool = True) -> bool:
        """Create fresh state or attach; existing-only mode never creates a ledger.

        Existing-only mode validates current contents but cannot prove history,
        physical Redis identity, or the absence of lost reservations.
        """
        if type(create_if_missing) is not bool:
            raise TypeError("create_if_missing must be a bool")
        reply = (
            await self._eval(scripts._INITIALIZE)
            if create_if_missing
            else await self._eval(scripts._CHECK_EXISTING, self._capacity, "")
        )
        if (
            type(reply) is not int
            or reply not in (0, 1)
            or (not create_if_missing and reply != 0)
        ):
            raise RuntimeError("Invalid reservation acknowledgement; outcome unknown")
        return reply == 1

    async def try_acquire(
        self, receipt_id: UUID, amount: int, *, lease_ms: int
    ) -> RedisReservation | None:
        """Atomically reserve capacity, or return None when full.

        A receipt ID is caller-provided so an ambiguous reply can be inspected.
        Reusing any ID is unsafe; an already-live ID raises rather than claiming
        that a second acquisition succeeded.
        """
        receipt_id = _uuid(receipt_id, receipt=True)
        amount, duration = _amount(amount, self._capacity), _duration(lease_ms)
        reply = await self._eval(
            scripts._ACQUIRE, self._capacity, f"lease:{receipt_id}", amount, duration
        )
        if (
            type(reply) not in (list, tuple)
            or len(reply) != 3
            or any(type(item) is not int for item in reply)
            or reply[0] not in (-1, 0, 1)
            or not 0 <= reply[1] <= self._capacity
            or not 0 <= reply[2] <= _MAX_TIMESTAMP
            or (reply[0] == 0 and reply[2] != 0)
            or (reply[0] != 0 and reply[2] == 0)
        ):
            raise RuntimeError("Invalid reservation acknowledgement; outcome unknown")
        if reply[0] == -1:
            raise RuntimeError("Receipt already active; inspect and reconcile")
        if reply[0] == 0:
            return None
        if reply[1] < amount:
            raise RuntimeError("Invalid reservation acknowledgement; outcome unknown")
        return RedisReservation(self._ledger_id, receipt_id, amount, reply[2])

    async def inspect(self, receipt_id: UUID) -> RedisReservation | None:
        """Read a receipt on the authoritative server; the result can immediately expire."""
        receipt_id = _uuid(receipt_id, receipt=True)
        reply = await self._eval(
            scripts._INSPECT, self._capacity, f"lease:{receipt_id}"
        )
        if (
            type(reply) not in (list, tuple)
            or len(reply) != 5
            or any(type(item) is not int for item in reply)
            or reply[0] not in (0, 1)
            or not 0 <= reply[1] <= self._capacity
            or not 0 <= reply[2] <= _MAX_RESERVATIONS
            or (reply[0] == 0 and (reply[3] != 0 or reply[4] != 0))
            or (
                reply[0] == 1
                and (
                    not 1 <= reply[3] <= reply[1]
                    or not 1 <= reply[4] <= _MAX_TIMESTAMP
                    or reply[2] < 1
                )
            )
        ):
            raise RuntimeError("Invalid reservation inspection")
        if reply[0] == 0:
            return None
        return RedisReservation(self._ledger_id, receipt_id, reply[3], reply[4])

    async def usage(self) -> RedisReservationUsage:
        """Read a point-in-time sum of unexpired reservations without creating one."""
        reply = await self._eval(scripts._USAGE, self._capacity, "")
        if (
            type(reply) not in (list, tuple)
            or len(reply) != 2
            or any(type(item) is not int for item in reply)
            or not 0 <= reply[0] <= self._capacity
            or not 0 <= reply[1] <= _MAX_RESERVATIONS
        ):
            raise RuntimeError("Invalid reservation usage")
        return RedisReservationUsage(reply[0], reply[1], self._capacity)

    async def list_active(self) -> list[RedisReservation]:
        """Return all live receipts observed atomically, for operator reconciliation.

        At most 1,024 receipts are returned. Results can expire or change
        immediately after the server snapshot; this is not an effect fence.
        """
        reply = await self._eval(scripts._LIST_ACTIVE, self._capacity, "")
        try:
            if (
                type(reply) not in (list, tuple)
                or len(reply) != 3
                or type(reply[0]) is not int
                or type(reply[1]) is not int
                or type(reply[2]) not in (list, tuple)
                or not 0 <= reply[0] <= self._capacity
                or not 0 <= reply[1] <= _MAX_RESERVATIONS
                or len(reply[2]) != reply[1]
            ):
                raise ValueError("Invalid inventory")
            receipts = []
            seen: set[UUID] = set()
            for item in reply[2]:
                if type(item) not in (list, tuple) or len(item) != 3:
                    raise ValueError("Invalid inventory")
                raw = item[0]
                if type(raw) is bytes:
                    raw = raw.decode("ascii")
                if type(raw) is not str:
                    raise ValueError("Invalid receipt")
                receipt_id = UUID(raw)
                if _uuid(receipt_id, receipt=True) in seen or str(receipt_id) != raw:
                    raise ValueError("Invalid receipt")
                seen.add(receipt_id)
                amount = _amount(item[1], self._capacity)
                deadline = item[2]
                if type(deadline) is not int or not 1 <= deadline <= _MAX_TIMESTAMP:
                    raise ValueError("Invalid deadline")
                receipts.append(
                    RedisReservation(self._ledger_id, receipt_id, amount, deadline)
                )
            if sum(item.amount for item in receipts) != reply[0]:
                raise ValueError("Invalid total")
            return sorted(receipts, key=lambda item: str(item.receipt_id))
        except Exception:  # noqa: BLE001 — malformed backend replies are untrusted
            _raise_if_cancelling()
            raise RuntimeError("Invalid reservation inventory") from None

    async def renew(
        self, receipt: RedisReservation, *, lease_ms: int
    ) -> RedisReservation | None:
        """Renew a still-live receipt; None means it is expired, missing or mismatched."""
        receipt = self._receipt(receipt)
        duration = _duration(lease_ms)
        reply = await self._eval(
            scripts._RENEW,
            self._capacity,
            f"lease:{receipt.receipt_id}",
            receipt.amount,
            duration,
            receipt.deadline_ms,
        )
        if type(reply) is not int or not 0 <= reply <= _MAX_TIMESTAMP:
            raise RuntimeError("Invalid reservation acknowledgement; outcome unknown")
        if reply == 0:
            return None
        return RedisReservation(
            self._ledger_id, receipt.receipt_id, receipt.amount, reply
        )

    async def release(self, receipt: RedisReservation) -> bool:
        """Release a matching, unexpired reservation; false means it was not live."""
        receipt = self._receipt(receipt)
        reply = await self._eval(
            scripts._RELEASE,
            self._capacity,
            f"lease:{receipt.receipt_id}",
            receipt.amount,
            receipt.deadline_ms,
        )
        if type(reply) is not int or reply not in (0, 1):
            raise RuntimeError("Invalid reservation acknowledgement; outcome unknown")
        return bool(reply)
