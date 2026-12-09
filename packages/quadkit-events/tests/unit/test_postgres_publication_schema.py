"""Fail-closed provisioning validation without database mutation."""

from unittest.mock import MagicMock

import pytest

from quadkit.contracts.data.sql.sql import InvalidIdentifierError
from quadkit.events.exceptions import EventStoreError
from quadkit.events.stores.postgres.publication_schema import (
    _validated_columns,
    install_publication_schema,
)


def columns():
    kinds = {
        "global_sequence": "bigint",
        "stream_id": "text",
        "stream_version": "integer",
        "event_id": "text",
        "event_type": "text",
        "event_data": "bytea",
        "metadata": "bytea",
        "timestamp": "timestamp with time zone",
    }
    return [
        {
            "name": name,
            "kind": kind,
            "notnull": name != "timestamp",
            "hasdefault": name == "global_sequence",
        }
        for name, kind in kinds.items()
    ]


@pytest.mark.parametrize(
    "defect",
    [
        "missing",
        "wrong_type",
        "nullable",
        "missing_default",
        "duplicate",
        "invalid_flag",
    ],
)
def test_source_catalog_validation(defect):
    rows = columns()
    if defect == "missing":
        rows.pop()
    elif defect == "wrong_type":
        rows[0]["kind"] = "integer"
    elif defect == "nullable":
        rows[1]["notnull"] = False
    elif defect == "missing_default":
        rows[0]["hasdefault"] = False
    elif defect == "duplicate":
        rows.append(rows[0])
    else:
        rows[0]["notnull"] = 1
    with pytest.raises(EventStoreError, match="source schema"):
        _validated_columns(rows)


def test_valid_source_catalog():
    _validated_columns(columns())


@pytest.mark.asyncio
async def test_invalid_names_and_connection_state_before_transaction():
    conn = MagicMock()
    with pytest.raises(ValueError, match="distinct"):
        await install_publication_schema(
            conn, events_table="events", feed_table="events", counter_table="counter"
        )
    with pytest.raises(InvalidIdentifierError):
        await install_publication_schema(
            conn, events_table="events;DROP", feed_table="feed", counter_table="counter"
        )
    conn.is_in_transaction.return_value = True
    with pytest.raises(EventStoreError, match="dedicated idle"):
        await install_publication_schema(
            conn, events_table="events", feed_table="feed", counter_table="counter"
        )
    conn.is_in_transaction.side_effect = OSError("private data")
    with pytest.raises(EventStoreError, match="inspect publication") as exc:
        await install_publication_schema(
            conn, events_table="events", feed_table="feed", counter_table="counter"
        )
    assert "private" not in str(exc.value)
    assert exc.value.__suppress_context__
    conn.transaction.assert_not_called()
