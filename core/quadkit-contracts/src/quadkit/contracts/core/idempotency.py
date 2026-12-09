"""Idempotency store contract."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from quadkit.contracts.domain.idempotency import IdempotencyRecord


@runtime_checkable
class IdempotencyStoreProtocol(Protocol):
    """Protocol for storing and checking idempotency keys."""

    async def get(self, key: str) -> Any | None:
        """Retrieve a stored result by idempotency key.

        Args:
            key: The idempotency key.

        Returns:
            The completed result, or ``None`` when the key is absent, expired,
            or pending without a completed value. Implementations may instead
            wait for a pending value; cancellation must propagate. ``None`` is
            reserved as a miss sentinel. Store failures raise.

        Note:
            Implementations return the unwrapped value directly — this is the
            shape implemented by every concrete store
            (:class:`~the optional provider module`,
            :class:`~the optional provider module`,
            :class:`~the optional provider module`,
            and the multimedia in-memory store) and consumed by
            :class:`~the optional provider module`.
            The previous revision declared a ``Result`` wrapper here that no
            implementation ever returned.
        """
        ...

    async def set(
        self,
        key: str,
        value: Any,
        ttl: float | None = None,
    ) -> None:
        """Store a result with an optional time-to-live.

        Args:
            key: The idempotency key.
            value: The result to store.
            ttl: Time-to-live in seconds, or ``None`` for no expiry.
        """
        ...

    async def delete(self, key: str) -> None:
        """Remove an idempotency record by key."""
        ...

    async def acquire(self, key: str, ttl: int) -> bool:
        """Atomically claim an idempotency key if it is not already held.

        Args:
            key: The idempotency key to acquire.
            ttl: Time-to-live in seconds for the claimed key.

        Returns:
            ``True`` if this caller should proceed.
            ``False`` if the key is already claimed.
            Store failures raise.
        """
        ...


@runtime_checkable
class OwnedIdempotencyStoreProtocol(Protocol):
    """Optional owner-checked claim completion and release.

    Each successful claim generates a fresh, unpredictable token. An acquired
    token is opaque and must be kept secret. Completion or release
    succeeds only while that exact claim is present and unexpired. A ``False``
    result means the caller no longer owns the claim. Store failures and
    cancellation can leave the mutation outcome unknown. Unconditional store
    writes/deletes bypass these checks and must not share this namespace.
    Ownership protects the record, not side effects in external systems.
    A claim whose lease expires can be taken by another worker while the
    first is still running, so a long operation must renew; renewal is
    mandatory for consumers and a store without it cannot serve one.
    """

    async def acquire_owned(self, key: str, ttl: int) -> str | None:
        """Claim for a positive whole-second lease; return a token or None."""
        ...

    async def complete_owned(
        self, key: str, token: str, value: Any, ttl: float | None = None
    ) -> bool:
        """Store a completed result only if the unexpired claim is owned."""
        ...

    async def renew_owned(self, key: str, token: str, ttl: int) -> bool:
        """Extend an owned, unexpired lease; ``False`` means it is no longer owned.

        Renewal is the consumer's defence against a handler that outlives its
        lease. Without it the record expires mid-handler, a second caller
        claims it, and an external effect fires twice. ``ttl`` is a positive
        whole number of seconds counted from the store's own clock, matching
        :meth:`acquire_owned`.
        """
        ...

    async def release_owned(self, key: str, token: str) -> bool:
        """Release only an owned, unexpired claim; callers decide if safe."""
        ...


@runtime_checkable
class IdempotencyRecordStoreProtocol(Protocol):
    """Optional capability for nonblocking, truthful record snapshots.

    A snapshot does not wait for pending work. ``None`` means missing or
    expired; a returned record can describe pending or complete work. Times
    describe the stored record, not the time at which it was inspected.
    """

    async def get_record(self, key: str) -> IdempotencyRecord | None:
        """Return a record snapshot, or None when missing or expired."""
        ...


@dataclass(frozen=True, slots=True)
class IdempotencyRequestContext:
    """Trusted principal and operation plus the complete semantic request payload.

    The caller must derive the principal from authentication, include tenant
    identity where applicable, and include all inputs affecting the operation.
    """

    principal: str
    operation: str
    payload: Any


@runtime_checkable
class IdempotencyMiddlewareProtocol(Protocol):
    """Protocol for HTTP idempotency deduplication middleware."""

    async def process(
        self,
        headers: dict[str, str],
        context: IdempotencyRequestContext | None,
        handler: Any,
        /,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """Run or replay a handler; keyed requests require a trusted context."""
        ...

    @property
    def ttl(self) -> float:
        """Default TTL (seconds) for cached idempotency results."""
        ...


__all__ = [
    "IdempotencyMiddlewareProtocol",
    "IdempotencyRecordStoreProtocol",
    "IdempotencyRequestContext",
    "IdempotencyStoreProtocol",
    "OwnedIdempotencyStoreProtocol",
]
