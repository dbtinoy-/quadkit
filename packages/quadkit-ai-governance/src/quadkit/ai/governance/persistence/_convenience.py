"""Shared convenience operations for concrete governance persistence stores."""

from __future__ import annotations

from typing import Protocol


class _Operations(Protocol):
    async def incr_gauge(self, key: str, delta: float, ttl: int) -> float: ...

    async def add_spend(self, key: str, amount: float, ttl: int) -> float: ...

    async def get_spend(self, key: str) -> float: ...


class GovernanceConvenience:
    """Implement protocol conveniences in structural, non-inheriting stores."""

    async def decr_gauge(self: _Operations, key: str, amount: float, ttl: int) -> float:
        """Decrease a gauge; the underlying backend defines concurrency semantics."""
        return await self.incr_gauge(key, -amount, ttl)

    async def incr_calendar(
        self: _Operations, key: str, period: str, amount: float, ttl: int
    ) -> float:
        """Accumulate usage in the period-scoped spend bucket."""
        return await self.add_spend(f"{key}:{period}", amount, ttl)

    async def get_calendar(self: _Operations, key: str, period: str) -> float:
        """Read a period-scoped spend bucket."""
        return await self.get_spend(f"{key}:{period}")
