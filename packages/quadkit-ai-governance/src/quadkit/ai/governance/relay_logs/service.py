"""Usage and rankings read service over persisted relay request logs.

Aggregates the ``ai_relay_request_logs`` table into per-user daily usage
and per-model rankings using only generic SQL, so the service works on
any backend.  Cost is summed as a decimal cast at the database and
normalised to a trimmed decimal string on the way out.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

from quadkit.contracts.ai.relay import (
    RelayDailyUsage,
    RelayModelRank,
    RelayModelRankBucket,
    RelayRequestLogEntry,
    RelayUsageServiceProtocol,
)
from quadkit.primitives import clock

if TYPE_CHECKING:
    from quadkit.contracts.data import DatabaseProviderProtocol

__all__ = ["RelayUsageService"]

_DAILY_USAGE = """
SELECT date(created_at) AS day,
       sum(prompt_tokens) AS prompt_tokens,
       sum(completion_tokens) AS completion_tokens,
       sum(cast(cost AS decimal)) AS cost
FROM ai_relay_request_logs
WHERE user_id = ? AND date(created_at) >= ?
GROUP BY date(created_at)
ORDER BY day
"""

_MODEL_RANK = """
SELECT model,
       sum(prompt_tokens) AS prompt_tokens,
       sum(completion_tokens) AS completion_tokens,
       sum(prompt_tokens + completion_tokens) AS total_tokens,
       count(*) AS request_count,
       sum(cast(cost AS decimal)) AS cost
FROM ai_relay_request_logs
WHERE date(created_at) >= ?
GROUP BY model
ORDER BY completion_tokens DESC
LIMIT ?
"""

_MODEL_RANK_WINDOW = """
SELECT model,
       sum(prompt_tokens) AS prompt_tokens,
       sum(completion_tokens) AS completion_tokens,
       sum(prompt_tokens + completion_tokens) AS total_tokens,
       count(*) AS request_count,
       sum(cast(cost AS decimal)) AS cost
FROM ai_relay_request_logs
WHERE created_at >= ? AND created_at <= ?
GROUP BY model
ORDER BY total_tokens DESC
LIMIT ?
"""

_LIST_REQUESTS = """
SELECT endpoint_kind, model, channel_name,
       status, created_at, prompt_tokens, completion_tokens, cost,
       latency_ms, error_code
FROM ai_relay_request_logs
WHERE date(created_at) >= ?
  AND (? IS NULL OR user_id = ?)
  AND (? IS NULL OR token_id = ?)
ORDER BY created_at DESC, request_id DESC
LIMIT ? OFFSET ?
"""


def _cost_text(value: object) -> str:
    """Trim a summed numeric cost to a short decimal string."""
    magnitude = round(float(str(value or "0")), 6)
    return str(Decimal(str(magnitude)))


def _int(value: object) -> int:
    """Coerce a DB aggregate value to int."""
    if isinstance(value, int):
        return value
    if isinstance(value, (str, float, Decimal)):
        return int(value)
    if value is None:
        return 0
    return int(str(value))


class RelayUsageService(RelayUsageServiceProtocol):
    """Aggregate reads over ``ai_relay_request_logs``.

    Args:
        db: A connected
            :class:`~quadkit.contracts.data.DatabaseProviderProtocol`
            resolved from the DI container.
    """

    def __init__(self, db: DatabaseProviderProtocol) -> None:
        self._db = db

    async def daily_usage(self, user_id: str, days: int) -> list[RelayDailyUsage]:
        """Aggregate tokens and cost per day for *user_id*.

        Args:
            user_id: The user to aggregate.
            days: Include entries from this many days back (inclusive).

        Returns:
            Daily aggregates ordered by day ascending.
        """
        cutoff = (clock.now().date() - timedelta(days=days - 1)).isoformat()
        result = await self._db.execute_query(_DAILY_USAGE, [user_id, cutoff])
        return [
            RelayDailyUsage(
                day=row["day"],
                prompt_tokens=int(row["prompt_tokens"] or 0),
                completion_tokens=int(row["completion_tokens"] or 0),
                cost=_cost_text(row["cost"]),
            )
            for row in result.rows
        ]

    @staticmethod
    def _rank_rows(rows: list[dict[str, object]]) -> list[RelayModelRank]:
        """Map aggregate rows to the shared relay ranking contract."""
        return [
            RelayModelRank(
                model=str(row["model"]),
                prompt_tokens=_int(row["prompt_tokens"] or 0),
                completion_tokens=_int(row["completion_tokens"] or 0),
                total_tokens=_int(row["total_tokens"] or 0),
                request_count=_int(row["request_count"] or 0),
                cost=_cost_text(row["cost"]),
            )
            for row in rows
        ]

    async def model_rank(self, days: int, limit: int) -> list[RelayModelRank]:
        """Rank models by completion tokens over the rolling window.

        Args:
            days: Include entries from this many days back (inclusive).
            limit: Maximum number of ranked models to return.

        Returns:
            Models ordered by completion token usage descending.
        """
        cutoff = (clock.now().date() - timedelta(days=days - 1)).isoformat()
        result = await self._db.execute_query(_MODEL_RANK, [cutoff, limit])
        return self._rank_rows(result.rows)

    async def model_rank_window(
        self,
        start: datetime,
        end: datetime,
        limit: int,
    ) -> list[RelayModelRank]:
        """Rank models inside an explicit inclusive UTC time window."""
        if end < start:
            raise ValueError("ranking window end must not precede start")
        result = await self._db.execute_query(
            _MODEL_RANK_WINDOW,
            [start.isoformat(), end.isoformat(), limit],
        )
        return self._rank_rows(result.rows)

    async def model_rank_history(
        self,
        start: datetime,
        end: datetime,
        bucket_seconds: int,
        limit: int,
    ) -> list[RelayModelRankBucket]:
        """Build fixed UTC buckets from the explicit-window contract.

        The reference implementation deliberately composes
        ``model_rank_window`` instead of embedding a dialect-specific epoch
        expression.  SQL providers can override this method with a grouped
        query while retaining identical bucket-boundary semantics.
        """
        if bucket_seconds <= 0:
            raise ValueError("ranking bucket_seconds must be positive")
        start_utc = (
            start.replace(tzinfo=UTC) if start.tzinfo is None else start.astimezone(UTC)
        )
        end_utc = end.replace(tzinfo=UTC) if end.tzinfo is None else end.astimezone(UTC)
        if end_utc < start_utc:
            raise ValueError("ranking history end must not precede start")

        epoch = int(start_utc.timestamp())
        first_bucket_epoch = epoch // bucket_seconds * bucket_seconds
        cursor = datetime.fromtimestamp(first_bucket_epoch, UTC)
        result: list[RelayModelRankBucket] = []
        while cursor <= end_utc:
            next_bucket = cursor + timedelta(seconds=bucket_seconds)
            window_start = max(start_utc, cursor)
            window_end = min(end_utc, next_bucket - timedelta(microseconds=1))
            ranks = await self.model_rank_window(
                window_start.replace(tzinfo=None),
                window_end.replace(tzinfo=None),
                limit,
            )
            result.extend(
                RelayModelRankBucket(
                    bucket_start=cursor,
                    model=rank.model,
                    prompt_tokens=rank.prompt_tokens,
                    completion_tokens=rank.completion_tokens,
                    total_tokens=rank.total_tokens,
                    request_count=rank.request_count,
                    cost=rank.cost,
                )
                for rank in ranks
            )
            cursor = next_bucket
        return result

    async def list_requests(
        self,
        days: int,
        page: int,
        page_size: int,
        *,
        user_id: str | None = None,
        token_id: str | None = None,
    ) -> list[RelayRequestLogEntry]:
        """List redacted recent request-log entries, newest first.

        Compatibility identifier fields are returned empty, including for
        historical rows that predate write-side redaction.

        Args:
            days: Include entries from this many days back (inclusive).
            page: One-based result page number.
            page_size: Maximum entries per page.
            user_id: Optional user filter; ``None`` matches all users.
            token_id: Optional token filter; ``None`` matches all tokens.

        Returns:
            The matching entries ordered by time descending.
        """
        cutoff = (clock.now().date() - timedelta(days=days - 1)).isoformat()
        result = await self._db.execute_query(
            _LIST_REQUESTS,
            [
                cutoff,
                user_id,
                user_id,
                token_id,
                token_id,
                page_size,
                (page - 1) * page_size,
            ],
        )
        return [
            RelayRequestLogEntry(
                request_id="",
                user_id="",
                token_id="",
                endpoint_kind=row["endpoint_kind"],
                model=row["model"],
                channel_name=row["channel_name"],
                status=row["status"],
                created_at=datetime.fromisoformat(row["created_at"]),
                prompt_tokens=int(row["prompt_tokens"] or 0),
                completion_tokens=int(row["completion_tokens"] or 0),
                cost=row["cost"],
                latency_ms=int(row["latency_ms"] or 0),
                error_code=row["error_code"],
            )
            for row in result.rows
        ]
