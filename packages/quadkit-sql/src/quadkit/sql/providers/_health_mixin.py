"""Health check and table existence mixin for DatabaseService."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from quadkit.contracts.core import HealthCheckResult, HealthStatus
from quadkit.logging import get_logger
from quadkit.logging.safe import safe_error_type
from quadkit.primitives import clock as ambient_clock
from quadkit.sql.exceptions import (
    DatabaseConnectionError,
    DatabaseError,
    DatabaseTimeoutError,
    QueryError,
)

logger = get_logger(__name__)


if TYPE_CHECKING:

    class _HealthMixinBase:
        boot: Any
        connection_pool: Any
        db_provider: Any
        name: Any
else:
    _HealthMixinBase = object


class _HealthMixin(_HealthMixinBase):
    """Mixin providing health check and table existence methods for DatabaseService.

    All ``self.*`` attribute accesses here are satisfied by ``DatabaseService.__init__``
    or sibling mixins; ```` comments suppress mypy errors
    for attributes not declared on this mixin but guaranteed to exist at runtime.
    """

    async def health_check(self, timeout: float = 5.0) -> HealthCheckResult:
        """Perform health checks on the database and connection pool.

        Returns:
            HealthCheckResult with status and details.
        """
        details = {}

        def get_status(h: Any) -> str:
            if h is None:
                return "unknown"
            status_obj = getattr(h, "status", None)
            if status_obj is not None:
                return getattr(status_obj, "value", str(status_obj))
            if isinstance(h, dict):
                return cast("str", h.get("status", "unknown"))
            return "unknown"

        def get_error(h: Any) -> str | None:
            if h is None:
                return None
            err = getattr(h, "error", None)
            if err is not None:
                return cast("str | None", err)
            return h.get("error") if isinstance(h, dict) else None

        def get_details(h: Any) -> dict[str, Any]:
            if h is None:
                return {}
            det = getattr(h, "details", None)
            if det is not None:
                return cast("dict[str, Any]", det)
            return h.get("details", {}) if isinstance(h, dict) else {}

        if self.db_provider and hasattr(self.db_provider, "health_check"):
            try:
                db_health = await self.db_provider.health_check()
                details["database"] = db_health
            except (
                DatabaseError,
                DatabaseConnectionError,
                DatabaseTimeoutError,
                QueryError,
                OSError,
                ConnectionError,
                RuntimeError,
                TimeoutError,
            ) as e:
                # A connection failure stringifies the DSN on most drivers, so
                # neither the retained log line nor the served health payload may
                # carry it. The type label is what an operator acts on.
                logger.error(
                    "DatabaseService.health_check encountered error: %s",
                    safe_error_type(e),
                )
                details["database"] = {
                    "status": "unhealthy",
                    # The documented `error` key, carrying the type label only:
                    # the aggregate result copies this value into `.error`, which
                    # a health endpoint serves.
                    "error": safe_error_type(e),
                }

        if self.connection_pool and hasattr(self.connection_pool, "health_check"):
            try:
                pool_health = await self.connection_pool.health_check()
                details["pool"] = pool_health
            except (
                DatabaseError,
                DatabaseConnectionError,
                DatabaseTimeoutError,
                QueryError,
                OSError,
                ConnectionError,
                RuntimeError,
                TimeoutError,
            ) as e:
                logger.error(
                    "DatabaseService.health_check encountered error: %s",
                    safe_error_type(e),
                )
                details["pool"] = {
                    "status": "unhealthy",
                    # The documented `error` key, carrying the type label only:
                    # the aggregate result copies this value into `.error`, which
                    # a health endpoint serves.
                    "error": safe_error_type(e),
                }

        if not details:
            return HealthCheckResult(
                status=HealthStatus.HEALTHY,
                component=self.name,
                checked_at=ambient_clock.now(),
            )

        statuses = [get_status(r) for r in details.values()]
        overall_status_str = "healthy"
        error_msg = None

        if any(s == "unhealthy" for s in statuses):
            overall_status_str = (
                "unhealthy" if all(s == "unhealthy" for s in statuses) else "degraded"
            )
            error_msgs = [
                get_error(r) for r in details.values() if get_status(r) == "unhealthy"
            ]
            error_msg = "; ".join(filter(None, error_msgs))
        elif any(s in {"warning", "degraded"} for s in statuses):
            overall_status_str = "degraded"

        try:
            overall_status = HealthStatus(overall_status_str)
        except ValueError:
            overall_status = HealthStatus.UNKNOWN

        aggregated_details: dict[str, Any] = {}
        for r in details.values():
            d = get_details(r)
            if isinstance(d, dict):
                aggregated_details.update(d)

        return HealthCheckResult(
            status=overall_status,
            error=error_msg,
            details=aggregated_details,
            component=self.name,
            checked_at=ambient_clock.now(),
        )

    async def table_exists(self, table_name: str) -> bool:
        """Check whether a table exists in the database.

        Args:
            table_name: The name of the table to check.

        Returns:
            True if the table exists, False otherwise.
        """
        if not self.db_provider:
            await self.boot()
        if hasattr(self.db_provider, "table_exists"):
            return cast(
                "bool",
                await self.db_provider.table_exists(table_name),
            )
        return False

    async def get_table_columns(self, table_name: str) -> list[dict[str, Any]]:
        """Return column metadata for *table_name* from the underlying provider.

        Args:
            table_name: The name of the table to inspect.

        Returns:
            Column descriptor dictionaries, or an empty list if unsupported.
        """
        if not self.db_provider:
            await self.boot()
        if hasattr(self.db_provider, "get_table_columns"):
            return cast(
                "list[dict[str, Any]]",
                await self.db_provider.get_table_columns(table_name),
            )
        return []
