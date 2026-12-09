"""State-machine acknowledgements and replay must fail closed."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from quadkit.contracts.data import InsertResult, QueryResult
from quadkit.contracts.workflow import StateTransitionRecord
from quadkit.workflow.state.machine import StateMachine
from quadkit.workflow.state.models import State, Transition
from quadkit.workflow.state.persistence import DatabaseStatePersistence


def query(rows, success=True):
    return QueryResult(
        rows=rows,
        row_count=len(rows),
        execution_time=0,
        success=success,
        error_message="PRIVATE_DB",
    )


class Transaction:
    async def __aenter__(self):
        return None

    async def __aexit__(self, *args):
        return False


def provider():
    db = MagicMock()
    db.name = "sqlite"
    db.transaction.return_value = Transaction()
    db.execute = AsyncMock(return_value=query([]))
    db.execute_query = AsyncMock(return_value=query([{"version": 0}]))
    db.execute_insert = AsyncMock(return_value=InsertResult(None, 1, 0, True))
    return db


def machine(store, hook=None):
    return StateMachine(
        [State("idle", {"go": Transition("go", "done")}, on_exit=hook), State("done")],
        "idle",
        store,
        "id",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [None, False, 1, "ok"])
async def test_schema_ack_failure_not_marked_ready(bad):
    db = provider()
    db.execute.return_value = bad
    store = DatabaseStatePersistence(db)
    with pytest.raises(RuntimeError, match="schema initialization failed"):
        await store.get_current_version("id")
    assert not store._schema_ready
    db.execute_query.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [
        query([], False),
        query([]),
        query([{"version": True}]),
        query([{"version": -1}]),
        query([{"version": "1"}]),
    ],
)
async def test_bad_version_read_never_becomes_zero(bad):
    db = provider()
    db.execute_query.return_value = bad
    with pytest.raises(RuntimeError):
        await DatabaseStatePersistence(db).append_transition(
            "id", "idle", "go", "done", 0
        )
    db.execute_insert.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [
        None,
        InsertResult(None, 0, 0, True),
        InsertResult(None, 2, 0, True),
        InsertResult(None, 1, 0, False),
        InsertResult(None, True, 0, True),
    ],
)
async def test_bad_insert_response_does_not_advance_machine(bad):
    db = provider()
    db.execute_insert.return_value = bad
    hook = AsyncMock()
    sm = machine(DatabaseStatePersistence(db), hook)
    with pytest.raises(RuntimeError, match="outcome unknown"):
        await sm.transition("go")
    assert (sm.current_state, sm.version) == ("idle", 0)
    hook.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("ack", [None, True, 0, 2, "1"])
async def test_custom_persistence_wrong_version_does_not_run_hooks(ack):
    store = MagicMock()
    store.append_transition = AsyncMock(return_value=ack)
    hook = AsyncMock()
    sm = machine(store, hook)
    with pytest.raises(RuntimeError, match="acknowledgement"):
        await sm.transition("go")
    assert (sm.current_state, sm.version) == ("idle", 0)
    hook.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "record",
    [
        StateTransitionRecord("other", 1, "idle", "go", "done", 1),
        StateTransitionRecord("id", 2, "idle", "go", "done", 1),
        StateTransitionRecord("id", 1, "done", "go", "done", 1),
        StateTransitionRecord("id", 1, "idle", "wrong", "done", 1),
        StateTransitionRecord("id", 1, "idle", "go", "missing", 1),
    ],
)
async def test_bad_history_preserves_machine_and_identity(record):
    store = MagicMock()
    store.load_transitions = AsyncMock(return_value=[record])
    sm = machine(store)
    with pytest.raises(RuntimeError, match="Invalid state transition history"):
        await sm.recover("id")
    assert (sm.current_state, sm.version, sm._machine_id) == ("idle", 0, "id")


@pytest.mark.asyncio
async def test_failed_transition_read_is_not_empty_history():
    db = provider()
    db.execute_query.return_value = query([], False)
    sm = machine(DatabaseStatePersistence(db))
    with pytest.raises(RuntimeError, match="read failed"):
        await sm.recover()
    assert (sm.current_state, sm.version) == ("idle", 0)
