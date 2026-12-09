"""The health payload must not carry a driver's error message.

A failed database connection stringifies the DSN on most drivers
(``could not connect to server: ... dsn=postgresql://user:pw@host/db``), and
``health_check`` used to pass ``str(exc)`` into both the retained log line and
the served payload. A health endpoint is scraped by monitoring and often
exposed to a load balancer, so that string reaches places a credential must
never reach.

These tests pin the payload shape rather than the implementation: they assert
the *type label* is present and that the message — which carries the secret —
is absent from both the payload and the log record.
"""

from __future__ import annotations

import asyncio

import pytest

from quadkit.sql.exceptions import DatabaseConnectionError
from quadkit.sql.providers._health_mixin import _HealthMixin

_SECRET = "postgresql://appuser:sup3rs3cret@db.internal:5432/prod"


class _FailingPool:
    """A pool whose health check raises with the DSN in its message."""

    async def health_check(self) -> dict[str, object]:
        raise DatabaseConnectionError(f"could not connect: dsn={_SECRET}")


class _Service(_HealthMixin):
    """Minimal DatabaseService stand-in for the mixin's attribute contract."""

    def __init__(self) -> None:
        self.name = "test"
        self.connection_pool = _FailingPool()
        self.db_provider = None


def test_health_payload_does_not_carry_the_driver_message() -> None:
    result = asyncio.run(_Service().health_check())

    # `.error` and `.details` are what a health endpoint serialises.
    rendered = repr((result.error, result.details))

    assert _SECRET not in rendered, "the health payload leaked the connection string"
    assert "sup3rs3cret" not in rendered


def test_health_payload_names_the_error_type() -> None:
    """Operators still need to distinguish a connection failure from a query failure."""
    result = asyncio.run(_Service().health_check())

    assert "DatabaseConnectionError" in str(result.error)


def test_log_record_does_not_carry_the_driver_message(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level("ERROR"):
        asyncio.run(_Service().health_check())

    assert _SECRET not in caplog.text
