"""TTL and capacity validation for the separate decorator result cache."""

from dataclasses import dataclass

import pytest

from quadkit.events.decorators.idempotency_cache import IdempotencyCache
from quadkit.events.decorators.idempotent import idempotent
from quadkit.primitives import clock as ambient_clock


@pytest.mark.parametrize(
    "ttl", [True, 0, -1, float("nan"), float("inf"), "5", 10**1000]
)
def test_invalid_ttl_rejected_before_handler_or_cache_mutation(ttl):
    calls = []
    with pytest.raises(ValueError, match="ttl"):
        idempotent(ttl=ttl)(calls.append)
    assert calls == []
    cache = IdempotencyCache()
    cache.set("key", "original")
    with pytest.raises(ValueError, match="ttl"):
        cache.set("key", "replacement", ttl)
    assert cache.get("key") == "original"
    with pytest.raises(ValueError, match="ttl"):
        IdempotencyCache(default_ttl=ttl)


@pytest.mark.parametrize("size", [True, 0, -1, 1.5, 10**1000])
def test_invalid_capacity_rejected(size):
    with pytest.raises(ValueError, match="max_size"):
        IdempotencyCache(max_size=size)


def test_inclusive_expiry_reuses_expired_entry_before_live_lru(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(ambient_clock, "timestamp", lambda: now[0])
    cache = IdempotencyCache(max_size=2)
    cache.set("soon", 1, 5)
    cache.set("live", 2, 20)
    assert cache.get("soon") == 1  # now the live entry is LRU
    now[0] = 105
    cache.set("new", 3)
    assert cache.get("soon", "missing") == "missing"
    assert cache.get("live") == 2
    assert cache.get("new") == 3


def test_clock_and_precision_failures_preserve_existing_entries(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(ambient_clock, "timestamp", lambda: now[0])
    cache = IdempotencyCache(max_size=1)
    cache.set("key", "old")
    with pytest.raises(ValueError, match="deadline"):
        cache.set("other", "new", 1e-30)
    now[0] = float("nan")
    with pytest.raises(RuntimeError, match="clock"):
        cache.get("key")
    with pytest.raises(RuntimeError, match="clock"):
        cache.set("other", "new")
    now[0] = 100.0
    assert cache.get("key") == "old"


def test_decorator_reexecutes_at_exact_deadline(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(ambient_clock, "timestamp", lambda: now[0])
    calls = []

    @dataclass
    class Command:
        idempotency_key: str

    @idempotent(ttl=5)
    def handler(command):
        calls.append(command)
        return len(calls)

    command = Command("one")
    assert handler(command) == 1
    now[0] = 105.0
    assert handler(command) == 2
