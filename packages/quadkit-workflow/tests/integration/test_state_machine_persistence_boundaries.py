"""Real SQL providers verify state transition insert acknowledgements."""

import os
from uuid import uuid4

import pytest

from quadkit.sql.providers.postgres_provider import PostgresProvider
from quadkit.sql.providers.sqlite_provider import SQLiteProvider
from quadkit.workflow.state.machine import StateMachine
from quadkit.workflow.state.models import State, Transition
from quadkit.workflow.state.persistence import DatabaseStatePersistence


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["sqlite", "postgres"])
async def test_roundtrip_and_suppressed_insert_does_not_advance(tmp_path, engine):
    if engine == "postgres" and not os.environ.get("QUADKIT_TEST_POSTGRES_URL"):
        pytest.skip("QUADKIT_TEST_POSTGRES_URL is required")
    provider = (
        PostgresProvider(os.environ["QUADKIT_TEST_POSTGRES_URL"])
        if engine == "postgres"
        else SQLiteProvider(str(tmp_path / "states.sqlite"))
    )
    await provider.connect()
    table = "states_" + uuid4().hex
    store = DatabaseStatePersistence(provider, table)

    def machine():
        return StateMachine(
            [State("idle", {"go": Transition("go", "done")}), State("done")],
            "idle",
            store,
            "id",
        )

    try:
        await store._ensure_schema()
        if engine == "postgres":
            result = await provider.execute(
                f"CREATE FUNCTION {table}_suppress() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NULL; END $$"
            )
            assert result.success is True
            result = await provider.execute(
                f"CREATE TRIGGER suppress_insert BEFORE INSERT ON {table} FOR EACH ROW EXECUTE FUNCTION {table}_suppress()"
            )
        else:
            result = await provider.execute(
                f"CREATE TRIGGER suppress_insert BEFORE INSERT ON {table} BEGIN SELECT RAISE(IGNORE); END"
            )
        assert result.success is True
        first = machine()
        with pytest.raises(RuntimeError, match="outcome unknown"):
            await first.transition("go")
        assert (first.current_state, first.version) == ("idle", 0)
        assert await store.get_current_version("id") == 0
        if engine == "postgres":
            await provider.execute(f"DROP TRIGGER suppress_insert ON {table}")
        else:
            await provider.execute("DROP TRIGGER suppress_insert")
        assert await first.transition("go") == "done"
        second = machine()
        assert await second.recover() == "done"
        assert second.version == 1
    finally:
        await provider.execute(f"DROP TABLE IF EXISTS {table}")
        if engine == "postgres":
            await provider.execute(f"DROP FUNCTION IF EXISTS {table}_suppress()")
        await provider.disconnect()


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["sqlite", "postgres"])
async def test_failed_response_after_commit_requires_recovery(tmp_path, engine):
    from contextlib import asynccontextmanager

    if engine == "postgres" and not os.environ.get("QUADKIT_TEST_POSTGRES_URL"):
        pytest.skip("QUADKIT_TEST_POSTGRES_URL is required")
    provider = (
        PostgresProvider(os.environ["QUADKIT_TEST_POSTGRES_URL"])
        if engine == "postgres"
        else SQLiteProvider(str(tmp_path / "ambiguous.sqlite"))
    )
    await provider.connect()
    table = "states_" + uuid4().hex
    store = DatabaseStatePersistence(provider, table)
    sm = StateMachine(
        [State("idle", {"go": Transition("go", "done")}), State("done")],
        "idle",
        store,
        "id",
    )
    original_transaction = provider.transaction
    try:
        await store._ensure_schema()

        @asynccontextmanager
        async def commit_then_fail():
            async with original_transaction() as conn:
                yield conn
            raise RuntimeError("simulated lost commit reply")

        provider.transaction = commit_then_fail
        with pytest.raises(RuntimeError, match="lost commit reply"):
            await sm.transition("go")
        assert (sm.current_state, sm.version) == ("idle", 0)
        provider.transaction = original_transaction
        assert await store.get_current_version("id") == 1
        assert await sm.recover() == "done"
        assert sm.version == 1
    finally:
        provider.transaction = original_transaction
        await provider.execute(f"DROP TABLE IF EXISTS {table}")
        await provider.disconnect()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_sqlite_local_admission_covers_post_commit_hook(tmp_path):
    import asyncio

    provider = SQLiteProvider(str(tmp_path / "admission.sqlite"))
    await provider.connect()
    store = DatabaseStatePersistence(provider)
    entered, release = asyncio.Event(), asyncio.Event()

    async def after_commit():
        entered.set()
        await release.wait()

    sm = StateMachine(
        [
            State("idle", {"go": Transition("go", "done")}, on_exit=after_commit),
            State("done"),
        ],
        "idle",
        store,
        "id",
    )
    task = None
    try:
        task = asyncio.create_task(sm.transition("go"))
        await asyncio.wait_for(entered.wait(), 2)
        assert await store.get_current_version("id") == 1
        assert (sm.current_state, sm.version) == ("done", 1)
        with pytest.raises(RuntimeError, match="already in progress"):
            await sm.recover()
        with pytest.raises(RuntimeError, match="already in progress"):
            await sm.transition("go")
        release.set()
        assert await task == "done"
        assert await sm.recover() == "done"
    finally:
        release.set()
        if task is not None and not task.done():
            await task
        await provider.disconnect()
