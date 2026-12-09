"""Lock ownership, provider errors, and token-bucket input boundaries."""

from __future__ import annotations

import asyncio
import math
import traceback
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from quadkit.contracts.data import QueryResult
from quadkit.tasks.concurrency.database_locking import DatabaseLockManager
from quadkit.tasks.concurrency.locking import LockManager
from quadkit.tasks.concurrency.rate_limit import (
    GlobalRateLimiter,
    QueueRateLimiter,
    TokenBucket,
)


@pytest.mark.parametrize("ttl", [0, -1, math.inf, -math.inf, math.nan, True, "30"])
def test_memory_lock_rejects_invalid_ttl(ttl: Any) -> None:
    """Nonpositive or nonfinite expiry cannot silently disable exclusion."""
    with pytest.raises(ValueError, match="timeout"):
        LockManager().acquire("job", ttl)


async def test_memory_lock_handle_cannot_reacquire_or_double_release() -> None:
    """Same-handle reuse and concurrent release cannot corrupt ownership."""
    manager = LockManager()
    lock = manager.acquire("job", 30)
    assert await lock.acquire()
    with pytest.raises(RuntimeError, match="already acquired"):
        await lock.acquire()
    await asyncio.gather(lock.release(), lock.release())
    assert await lock.acquire()
    await lock.release()


@pytest.mark.parametrize("method", ["acquire", "try_acquire"])
@pytest.mark.parametrize("tokens", [0, -1, 1.5, True, 6])
async def test_token_bucket_rejects_invalid_requests(method: str, tokens: Any) -> None:
    """Negative tokens cannot increase quota and impossible requests fail fast."""
    bucket = TokenBucket(5, 1)
    with pytest.raises(ValueError, match="tokens"):
        await getattr(bucket, method)(tokens)
    assert bucket.available_tokens == 5


@pytest.mark.parametrize(
    ("capacity", "rate", "initial"),
    [
        (0, 1, None),
        (-1, 1, None),
        (math.nan, 1, None),
        (math.inf, 1, None),
        (1, 0, None),
        (1, -1, None),
        (1, math.inf, None),
        (1, math.nan, None),
        (1, 1, -1),
        (1, 1, 2),
        (1, 1, math.nan),
        (True, 1, None),
    ],
)
def test_bucket_rejects_invalid_configuration(
    capacity: Any, rate: Any, initial: Any
) -> None:
    """Impossible or malformed bucket configuration fails at construction."""
    with pytest.raises(
        ValueError, match=r"capacity|refill_rate|initial_tokens|rate|per|burst"
    ):
        TokenBucket(capacity, rate, initial)


@pytest.mark.parametrize(
    ("rate", "per", "burst"),
    [
        (0, 1, None),
        (-1, 1, None),
        (True, 1, None),
        (1, 0, None),
        (1, math.nan, None),
        (1, 1, 0),
        (1, 1, -1),
        (1, 1, True),
    ],
)
def test_rate_limiter_rejects_invalid_configuration(
    rate: Any, per: Any, burst: Any
) -> None:
    """Both queue and global limiters enforce the same configuration."""
    with pytest.raises(
        ValueError, match=r"capacity|refill_rate|initial_tokens|rate|per|burst"
    ):
        GlobalRateLimiter(rate, per, burst)
    with pytest.raises(
        ValueError, match=r"capacity|refill_rate|initial_tokens|rate|per|burst"
    ):
        QueueRateLimiter().add_limit("queue", rate, per, burst)


async def test_rate_bucket_refill_does_not_credit_clock_rewind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-monotonic test clock cannot produce negative or duplicated refill."""
    from quadkit.tasks.concurrency import rate_limit

    clock = [100.0]
    monkeypatch.setattr(rate_limit.ambient_clock, "monotonic", lambda: clock[0])
    bucket = TokenBucket(10, 1, 0)
    clock[0] = 90
    assert not await bucket.try_acquire()
    clock[0] = 100
    assert not await bucket.try_acquire()
    clock[0] = 101
    assert await bucket.try_acquire()


@pytest.mark.parametrize("surface", ["execute", "modify"])
@pytest.mark.parametrize("action", ["create", "write", "read"])
async def test_database_lock_rejects_failed_query_result(
    surface: str, action: str
) -> None:
    """Failed provider envelopes must not look like contention or missing rows."""
    failed = QueryResult([], 0, 0, False, "PRIVATE_DB_SENTINEL")
    ok = QueryResult([], 0, 0, True)
    if surface == "execute":
        db = SimpleNamespace(name="sqlite", execute=AsyncMock(return_value=ok))
        write = db.execute
        read = db.execute
    else:
        db = SimpleNamespace(
            name="sqlite",
            execute_modify=AsyncMock(return_value=0),
            execute_query=AsyncMock(return_value=ok),
        )
        write = db.execute_modify
        read = db.execute_query
    manager = DatabaseLockManager(db)
    if action == "create":
        write.return_value = failed
        pending = manager.ensure_table()
    else:
        await manager.ensure_table()
        if action == "write":
            write.return_value = failed
            pending = manager.acquire("job", "holder")
        else:
            read.return_value = failed
            pending = manager.snapshot("job")
    with pytest.raises(RuntimeError, match="outcome is unknown") as caught:
        await pending
    assert "PRIVATE_DB_SENTINEL" not in "".join(
        traceback.format_exception(caught.value)
    )
    if action == "create":
        assert not manager._table_ready


async def test_database_lock_rejects_ambiguous_write_acknowledgement() -> None:
    """A write with no affected count cannot be mistaken for contention."""
    db = SimpleNamespace(name="sqlite", execute=AsyncMock(return_value=None))
    manager = DatabaseLockManager(db, ensure_table=False)
    with pytest.raises(RuntimeError, match="outcome is unknown"):
        await manager.acquire("job", "holder")


@pytest.mark.parametrize("ttl", [0, -1, math.inf, -math.inf, math.nan, True, "30"])
async def test_database_lock_rejects_invalid_ttl(ttl: Any) -> None:
    """Invalid leases are rejected without touching the database."""
    db = SimpleNamespace(name="sqlite", execute=AsyncMock())
    manager = DatabaseLockManager(db)
    with pytest.raises(ValueError, match="ttl_seconds"):
        await manager.acquire("job", "holder", ttl)
    db.execute.assert_not_awaited()


async def test_rate_bucket_concurrent_acquisition_is_bounded() -> None:
    """Simultaneous callers cannot consume more than the initial capacity."""
    bucket = TokenBucket(5, 0.00001)
    claims = await asyncio.gather(*(bucket.try_acquire() for _ in range(30)))
    assert sum(claims) == 5


async def test_waiting_rate_bucket_cancellation_does_not_consume_tokens() -> None:
    """Cancelling a blocked waiter leaves future refill usable."""
    bucket = TokenBucket(1, 1, 0)
    task = asyncio.create_task(bucket.acquire())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert bucket.available_tokens < 1


@pytest.mark.parametrize("timeout", [-1, math.nan, math.inf, True])
async def test_memory_lock_rejects_invalid_wait_timeout(timeout: Any) -> None:
    """Bad wait limits cannot become endless polling."""
    lock = LockManager().acquire("key")
    with pytest.raises(ValueError, match="wait timeout"):
        await lock.acquire_wait(timeout)


async def test_database_handle_release_is_idempotent_and_serialized() -> None:
    """Only one of two concurrent releases issues a successful deletion."""
    db = SimpleNamespace(
        name="sqlite", execute=AsyncMock(return_value=QueryResult([], 1, 0, True))
    )
    manager = DatabaseLockManager(db, ensure_table=False)
    handle = await manager.acquire("job", "holder")
    assert handle is not None
    assert await asyncio.gather(handle.release(), handle.release()) == [True, False]
    assert db.execute.await_count == 2


async def test_database_handle_failed_release_can_be_reconciled_or_retried() -> None:
    """A failed release is not marked as definitely completed on the handle."""
    db = SimpleNamespace(
        name="sqlite", execute=AsyncMock(return_value=QueryResult([], 1, 0, True))
    )
    manager = DatabaseLockManager(db, ensure_table=False)
    handle = await manager.acquire("job", "holder")
    assert handle is not None
    db.execute.side_effect = [
        QueryResult([], 0, 0, False, "private"),
        QueryResult([], 1, 0, True),
    ]
    with pytest.raises(RuntimeError, match="outcome is unknown"):
        await handle.release()
    assert await handle.release() is True


async def test_unknown_create_result_does_not_mark_table_ready() -> None:
    """A provider returning no DDL acknowledgment cannot establish a schema."""
    db = SimpleNamespace(name="sqlite", execute=AsyncMock(return_value=None))
    manager = DatabaseLockManager(db)
    with pytest.raises(RuntimeError, match="outcome is unknown"):
        await manager.ensure_table()
    assert not manager._table_ready


def test_database_lock_column_aliases_are_rejected() -> None:
    """Ownership columns cannot alias each other or a configured extra column."""
    db = SimpleNamespace(name="sqlite", execute=AsyncMock())
    with pytest.raises(ValueError, match="distinct"):
        DatabaseLockManager(db, token_column="LOCKED_BY")
    with pytest.raises(ValueError, match="distinct"):
        DatabaseLockManager(db, extra_columns=("owner_token",))
    with pytest.raises(ValueError, match="plain SQL identifier"):
        DatabaseLockManager(db, table="locks\n")


@pytest.mark.parametrize("clock_value", [math.nan, math.inf, -math.inf, True])
async def test_invalid_database_clock_fails_closed(clock_value: Any) -> None:
    """Invalid wall-clock readings never create perpetual or bogus leases."""
    db = SimpleNamespace(
        name="sqlite", execute=AsyncMock(return_value=QueryResult([], 1, 0, True))
    )
    manager = DatabaseLockManager(db, ensure_table=False, clock=lambda: clock_value)
    with pytest.raises(RuntimeError, match="clock"):
        await manager.acquire("job", "holder")
    db.execute.assert_not_awaited()


async def test_zero_handle_renewal_does_not_fall_back_to_original_ttl() -> None:
    """An explicitly invalid renewal TTL is rejected before any write."""
    db = SimpleNamespace(
        name="sqlite", execute=AsyncMock(return_value=QueryResult([], 1, 0, True))
    )
    manager = DatabaseLockManager(db, ensure_table=False)
    handle = await manager.acquire("job", "holder")
    assert handle is not None
    with pytest.raises(ValueError, match="ttl_seconds"):
        await handle.renew(0)
    assert db.execute.await_count == 1
