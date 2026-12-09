"""Redis persistence failures do not expose driver details or invent success."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.ai.governance.exceptions import GovernancePersistenceError
from quadkit.ai.governance.persistence.redis_backend import RedisGovernancePersistence

pytestmark = pytest.mark.unit


class _DriverError(Exception):
    """Stand-in for a redis-py error (RedisError subclass, not builtin)."""


class TestRedisGovernancePersistence:
    @pytest.mark.asyncio
    async def test_query_calendar_fails_without_leaking_driver_text(
        self, capsys
    ) -> None:
        secret = "REDIS_DRIVER_SECRET_SENTINEL"
        cache = MagicMock()
        cache.get = AsyncMock(side_effect=_DriverError(secret))

        persistence = RedisGovernancePersistence(cache)

        with pytest.raises(GovernancePersistenceError) as exc:
            await persistence.query_calendar("key", 0.0, 10.0)
        captured = capsys.readouterr()
        assert secret not in str(exc.value) + captured.out + captured.err
