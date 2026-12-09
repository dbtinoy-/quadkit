"""Unit tests for the Redis reservation ledger against a scripted eval client.

The live-Redis suite (`tests/integration/test_redis_reservations.py`) proves
atomicity against a real server but never runs in the gates. This module pins
the ledger's other half — constructor validation, acknowledgement validation,
receipt ownership, driver-error redaction, and cancellation — with a fake
client, so the floor measures the enforcement code, not just its absence.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid1, uuid4

import pytest

from quadkit.ai.governance.resource import _redis_reservation_scripts as scripts
from quadkit.ai.governance.resource import redis_reservations as reservations
from quadkit.ai.governance.resource.redis_reservations import (
    RedisReservation,
    RedisReservationLedger,
)

_MAX_TIMESTAMP = 2**53 - 1
_DEADLINE = 1_700_000_000_000


class _FakeRedis:
    """Scripted async eval client: each script maps to a reply or an error."""

    def __init__(self, replies: dict[str, Any]) -> None:
        self._replies = replies
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def eval(self, script: str, *args: Any) -> Any:
        self.calls.append((script, args))
        outcome = self._replies[script]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _ledger(replies: dict[str, Any], *, capacity: int = 10) -> RedisReservationLedger:
    return RedisReservationLedger(
        _FakeRedis(replies), f"ns-{uuid4().hex}", uuid4(), capacity
    )


def _receipt(ledger: RedisReservationLedger, **overrides: Any) -> RedisReservation:
    values: dict[str, Any] = {
        "ledger_id": ledger._ledger_id,
        "receipt_id": uuid4(),
        "amount": 2,
        "deadline_ms": _DEADLINE,
    }
    values.update(overrides)
    return RedisReservation(**values)


class TestConstruction:
    def test_key_and_identity_derive_from_namespace_ledger_and_capacity(self) -> None:
        ledger_id = uuid4()
        first = RedisReservationLedger(_FakeRedis({}), "orders", ledger_id, 10)
        assert first._identity == f"quadkit.reservations.v1:{ledger_id}:10"
        assert first._key.startswith("quadkit:governance:reservations:v1:")
        assert len(first._key.rsplit(":", 1)[1]) == 64
        second = RedisReservationLedger(_FakeRedis({}), "refunds", ledger_id, 10)
        assert second._key != first._key

    @pytest.mark.parametrize(
        "namespace", ["", "   ", None, 123, b"bytes", "x" * 513, "\ud800"]
    )
    def test_bad_namespace_rejected(self, namespace: Any) -> None:
        with pytest.raises(ValueError, match="namespace"):
            RedisReservationLedger(_FakeRedis({}), namespace, uuid4(), 10)

    @pytest.mark.parametrize("ledger_id", ["not-a-uuid", None, 123, UUID(int=0)])
    def test_bad_ledger_id_rejected(self, ledger_id: Any) -> None:
        with pytest.raises(ValueError, match="UUID"):
            RedisReservationLedger(_FakeRedis({}), "ns", ledger_id, 10)

    @pytest.mark.parametrize("capacity", [0, -1, 1_000_000_001, "10", None, True, 2.0])
    def test_bad_capacity_rejected(self, capacity: Any) -> None:
        with pytest.raises(ValueError, match="ledger capacity"):
            RedisReservationLedger(_FakeRedis({}), "ns", uuid4(), capacity)

    def test_capacity_ceiling_accepted(self) -> None:
        ledger = RedisReservationLedger(_FakeRedis({}), "ns", uuid4(), 1_000_000_000)
        assert ledger._capacity == 1_000_000_000

    @pytest.mark.parametrize("client", [None, object(), "redis", 42])
    def test_client_without_eval_rejected(self, client: Any) -> None:
        with pytest.raises(TypeError, match="asynchronous Redis eval client"):
            RedisReservationLedger(client, "ns", uuid4(), 10)

    def test_client_with_non_callable_eval_rejected(self) -> None:
        client = type("Bare", (), {"eval": "not-callable"})()
        with pytest.raises(TypeError, match="asynchronous Redis eval client"):
            RedisReservationLedger(client, "ns", uuid4(), 10)


class TestEvalContract:
    async def test_eval_passes_key_and_identity_first(self) -> None:
        ledger = _ledger({scripts._USAGE: [0, 0]})
        await ledger.usage()
        client = ledger._client
        assert len(client.calls) == 1
        script, args = client.calls[0]
        assert script == scripts._USAGE
        assert args[:3] == (1, ledger._key, ledger._identity)

    async def test_driver_error_is_redacted_and_detached(self) -> None:
        ledger = _ledger({scripts._USAGE: RuntimeError("secret-key-material-12345")})
        with pytest.raises(RuntimeError, match="outcome unknown") as exc_info:
            await ledger.usage()
        assert "12345" not in str(exc_info.value)
        assert exc_info.value.__cause__ is None

    async def test_cancellation_before_io_raises_cancelled(self) -> None:
        ledger = _ledger({scripts._USAGE: [0, 0]})

        class _Cancelling:
            def cancelling(self) -> int:
                return 1

        with (
            patch.object(asyncio, "current_task", return_value=_Cancelling()),
            pytest.raises(asyncio.CancelledError),
        ):
            await ledger.usage()
        assert ledger._client.calls == []


class TestInitialize:
    async def test_create_returns_true_on_fresh_ledger(self) -> None:
        assert await _ledger({scripts._INITIALIZE: 1}).initialize() is True

    async def test_create_returns_false_when_ledger_exists(self) -> None:
        assert await _ledger({scripts._INITIALIZE: 0}).initialize() is False

    @pytest.mark.parametrize("reply", [2, -1, "1", None, [1], 1.0])
    async def test_create_rejects_malformed_ack(self, reply: Any) -> None:
        with pytest.raises(RuntimeError, match="Invalid reservation acknowledgement"):
            await _ledger({scripts._INITIALIZE: reply}).initialize()

    async def test_existing_only_mode_attaches_without_creating(self) -> None:
        ledger = _ledger({scripts._CHECK_EXISTING: 0})
        assert await ledger.initialize(create_if_missing=False) is False
        script, args = ledger._client.calls[0]
        assert script == scripts._CHECK_EXISTING
        assert args[3:] == (10, "")

    async def test_existing_only_mode_rejects_create_reply(self) -> None:
        with pytest.raises(RuntimeError, match="Invalid reservation acknowledgement"):
            await _ledger({scripts._CHECK_EXISTING: 1}).initialize(
                create_if_missing=False
            )

    @pytest.mark.parametrize("flag", [1, "yes", None])
    async def test_create_flag_must_be_bool(self, flag: Any) -> None:
        with pytest.raises(TypeError, match="create_if_missing must be a bool"):
            await _ledger({}).initialize(create_if_missing=flag)


class TestTryAcquire:
    async def test_happy_path_returns_receipt(self) -> None:
        ledger = _ledger({scripts._ACQUIRE: [1, 5, _DEADLINE]})
        receipt_id = uuid4()
        receipt = await ledger.try_acquire(receipt_id, 5, lease_ms=1000)
        assert receipt == RedisReservation(ledger._ledger_id, receipt_id, 5, _DEADLINE)

    async def test_full_ledger_returns_none(self) -> None:
        assert (
            await _ledger({scripts._ACQUIRE: [0, 10, 0]}).try_acquire(
                uuid4(), 1, lease_ms=1000
            )
            is None
        )

    async def test_reused_receipt_id_raises_for_reconciliation(self) -> None:
        with pytest.raises(RuntimeError, match="already active"):
            await _ledger({scripts._ACQUIRE: [-1, 5, _DEADLINE]}).try_acquire(
                uuid4(), 5, lease_ms=1000
            )

    @pytest.mark.parametrize(
        "reply",
        [
            [1, 5],
            [1, 5, _DEADLINE, 0],
            "acquired",
            None,
            [1, "5", _DEADLINE],
            [2, 5, _DEADLINE],
            [1, 11, _DEADLINE],
            [1, -1, _DEADLINE],
            [1, 5, _MAX_TIMESTAMP + 1],
            [1, 5, -1],
            [0, 5, _DEADLINE],
            [1, 5, 0],
        ],
    )
    async def test_malformed_ack_rejected(self, reply: Any) -> None:
        with pytest.raises(RuntimeError, match="Invalid reservation acknowledgement"):
            await _ledger({scripts._ACQUIRE: reply}).try_acquire(
                uuid4(), 5, lease_ms=1000
            )

    async def test_used_below_amount_rejected(self) -> None:
        with pytest.raises(RuntimeError, match="Invalid reservation acknowledgement"):
            await _ledger({scripts._ACQUIRE: [1, 4, _DEADLINE]}).try_acquire(
                uuid4(), 5, lease_ms=1000
            )

    @pytest.mark.parametrize("receipt_id", ["id", None, UUID(int=0), uuid1()])
    async def test_receipt_id_must_be_uuid4(self, receipt_id: Any) -> None:
        with pytest.raises(ValueError, match="UUID"):
            await _ledger({}).try_acquire(receipt_id, 1, lease_ms=1000)

    @pytest.mark.parametrize("amount", [0, -1, 11, "1", None])
    async def test_amount_validated_against_capacity(self, amount: Any) -> None:
        with pytest.raises(ValueError, match="ledger capacity"):
            await _ledger({}).try_acquire(uuid4(), amount, lease_ms=1000)

    @pytest.mark.parametrize("lease_ms", [0, -1, 86_400_001, "1000", None])
    async def test_lease_validated(self, lease_ms: Any) -> None:
        with pytest.raises(ValueError, match="lease_ms"):
            await _ledger({}).try_acquire(uuid4(), 1, lease_ms=lease_ms)


class TestInspect:
    async def test_live_receipt_returned(self) -> None:
        ledger = _ledger({scripts._INSPECT: [1, 5, 3, 2, _DEADLINE]})
        receipt_id = uuid4()
        assert await ledger.inspect(receipt_id) == RedisReservation(
            ledger._ledger_id, receipt_id, 2, _DEADLINE
        )

    async def test_missing_receipt_returns_none(self) -> None:
        assert (
            await _ledger({scripts._INSPECT: [0, 0, 0, 0, 0]}).inspect(uuid4()) is None
        )

    @pytest.mark.parametrize(
        "reply",
        [
            [1, 5, 3, 2],
            [1, 5, 3, 2, _DEADLINE, 0],
            "receipt",
            [1, "5", 3, 2, _DEADLINE],
            [2, 5, 3, 2, _DEADLINE],
            [1, 11, 3, 2, _DEADLINE],
            [1, 5, 1025, 2, _DEADLINE],
            [0, 0, 0, 1, 0],
            [0, 0, 0, 0, 1],
            [1, 5, 3, 0, _DEADLINE],
            [1, 5, 3, 6, _DEADLINE],
            [1, 5, 3, 2, 0],
            [1, 5, 3, 2, _MAX_TIMESTAMP + 1],
            [1, 5, 0, 2, _DEADLINE],
        ],
    )
    async def test_malformed_inspection_rejected(self, reply: Any) -> None:
        with pytest.raises(RuntimeError, match="Invalid reservation inspection"):
            await _ledger({scripts._INSPECT: reply}).inspect(uuid4())

    async def test_receipt_id_validated(self) -> None:
        with pytest.raises(ValueError, match="version 4 receipt"):
            await _ledger({}).inspect(uuid1())


class TestUsage:
    async def test_point_in_time_usage(self) -> None:
        usage = await _ledger({scripts._USAGE: [7, 3]}).usage()
        assert (usage.used, usage.active, usage.capacity) == (7, 3, 10)

    @pytest.mark.parametrize(
        "reply", [[7], [7, 3, 1], "usage", [-1, 3], [11, 3], [7, 1025], ["7", 3], None]
    )
    async def test_malformed_usage_rejected(self, reply: Any) -> None:
        with pytest.raises(RuntimeError, match="Invalid reservation usage"):
            await _ledger({scripts._USAGE: reply}).usage()


class TestListActive:
    def _reply(self, items: list[list[Any]]) -> list[Any]:
        return [sum(item[1] for item in items), len(items), items]

    async def test_inventory_sorted_and_decoded(self) -> None:
        first, second = uuid4(), uuid4()
        ordered = sorted([str(first), str(second)])
        reply = self._reply(
            [
                [ordered[1], 3, _DEADLINE],
                [ordered[0].encode("ascii"), 2, _DEADLINE + 1],
            ]
        )
        ledger = _ledger({scripts._LIST_ACTIVE: reply})
        found = await ledger.list_active()
        assert [str(item.receipt_id) for item in found] == ordered
        assert [(item.amount, item.deadline_ms) for item in found] == [
            (2, _DEADLINE + 1),
            (3, _DEADLINE),
        ]
        assert all(item.ledger_id == ledger._ledger_id for item in found)

    async def test_empty_inventory(self) -> None:
        assert await _ledger({scripts._LIST_ACTIVE: [0, 0, []]}).list_active() == []

    @pytest.mark.parametrize(
        "reply",
        [
            [0, 0],
            "inventory",
            None,
            ["0", 0, []],
            [0, "0", []],
            [0, 0, {}],
            [11, 0, []],
            [-1, 0, []],
            [0, 1025, []],
            [0, 1, []],
            [5, 1, [[str(uuid4()), 2, _DEADLINE]]],
        ],
    )
    async def test_malformed_envelope_rejected(self, reply: Any) -> None:
        with pytest.raises(RuntimeError, match="Invalid reservation inventory"):
            await _ledger({scripts._LIST_ACTIVE: reply}).list_active()

    async def test_malformed_entries_rejected(self) -> None:
        rid = str(uuid4())
        bad_items: list[Any] = [
            [rid, 2],
            "entry",
            [[rid], 2, _DEADLINE],
            ["not-a-uuid", 2, _DEADLINE],
            [rid.upper(), 2, _DEADLINE],
            [str(uuid1()), 2, _DEADLINE],
            [str(UUID(int=0)), 2, _DEADLINE],
            [rid, 0, _DEADLINE],
            [rid, 11, _DEADLINE],
            [rid, 2, 0],
            [rid, 2, _MAX_TIMESTAMP + 1],
            [rid, 2, "tomorrow"],
        ]
        for item in bad_items:
            reply = [2 if isinstance(item, list) and len(item) == 3 else 0, 1, [item]]
            with pytest.raises(RuntimeError, match="Invalid reservation inventory"):
                await _ledger({scripts._LIST_ACTIVE: reply}).list_active()

    async def test_duplicate_receipt_rejected(self) -> None:
        rid = str(uuid4())
        reply = [4, 2, [[rid, 2, _DEADLINE], [rid, 2, _DEADLINE]]]
        with pytest.raises(RuntimeError, match="Invalid reservation inventory"):
            await _ledger({scripts._LIST_ACTIVE: reply}).list_active()

    async def test_driver_error_keeps_eval_message_not_inventory_message(self) -> None:
        # list_active awaits _eval OUTSIDE its validation try-block, so a
        # driver failure reports "outcome unknown" (a transport fault) rather
        # than "invalid inventory" (an untrusted-reply fault). Distinct
        # messages for distinct failures is the point; pin it.
        ledger = _ledger({scripts._LIST_ACTIVE: ConnectionError("redis down")})
        with pytest.raises(RuntimeError, match="outcome unknown") as exc_info:
            await ledger.list_active()
        assert exc_info.value.__cause__ is None


class TestRenewRelease:
    async def test_renew_returns_extended_receipt(self) -> None:
        ledger = _ledger({scripts._RENEW: _DEADLINE + 5000})
        receipt = _receipt(ledger)
        renewed = await ledger.renew(receipt, lease_ms=5000)
        assert renewed == RedisReservation(
            ledger._ledger_id, receipt.receipt_id, 2, _DEADLINE + 5000
        )

    async def test_renew_missing_returns_none(self) -> None:
        ledger = _ledger({scripts._RENEW: 0})
        assert await ledger.renew(_receipt(ledger), lease_ms=1000) is None

    @pytest.mark.parametrize("reply", [-1, _MAX_TIMESTAMP + 1, "later", None, [1]])
    async def test_renew_rejects_malformed_ack(self, reply: Any) -> None:
        ledger = _ledger({scripts._RENEW: reply})
        with pytest.raises(RuntimeError, match="Invalid reservation acknowledgement"):
            await ledger.renew(_receipt(ledger), lease_ms=1000)

    async def test_release_true_and_false(self) -> None:
        live = _ledger({scripts._RELEASE: 1})
        assert await live.release(_receipt(live)) is True
        gone = _ledger({scripts._RELEASE: 0})
        assert await gone.release(_receipt(gone)) is False

    @pytest.mark.parametrize("reply", [2, -1, "1", None])
    async def test_release_rejects_malformed_ack(self, reply: Any) -> None:
        ledger = _ledger({scripts._RELEASE: reply})
        with pytest.raises(RuntimeError, match="Invalid reservation acknowledgement"):
            await ledger.release(_receipt(ledger))

    async def test_foreign_receipt_rejected(self) -> None:
        ledger = _ledger({scripts._RELEASE: 1})
        foreign = _receipt(ledger, ledger_id=uuid4())
        with pytest.raises(ValueError, match="must belong to this ledger"):
            await ledger.release(foreign)
        with pytest.raises(ValueError, match="must belong to this ledger"):
            await ledger.renew(foreign, lease_ms=1000)

    @pytest.mark.parametrize(
        "overrides",
        [
            {"receipt_id": "plain-string"},
            {"receipt_id": uuid1()},
            {"amount": 0},
            {"amount": 11},
            {"deadline_ms": 0},
            {"deadline_ms": _MAX_TIMESTAMP + 1},
            {"deadline_ms": "soon"},
        ],
    )
    async def test_receipt_fields_validated(self, overrides: dict[str, Any]) -> None:
        ledger = _ledger({scripts._RELEASE: 1})
        with pytest.raises(
            ValueError, match=r"UUID|ledger capacity|Invalid receipt deadline"
        ):
            await ledger.release(_receipt(ledger, **overrides))

    async def test_non_receipt_rejected(self) -> None:
        with pytest.raises(ValueError, match="must belong to this ledger"):
            await _ledger({scripts._RELEASE: 1}).release("receipt")  # type: ignore[arg-type]

    async def test_renew_lease_validated(self) -> None:
        ledger = _ledger({})
        with pytest.raises(ValueError, match="lease_ms"):
            await ledger.renew(_receipt(ledger), lease_ms=0)


class TestModuleSurface:
    def test_public_names_importable(self) -> None:
        assert set(reservations.__all__) == {
            "RedisReservation",
            "RedisReservationLedger",
            "RedisReservationUsage",
        }
