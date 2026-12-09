"""Real SQL single-use pause claims and interrupted continuation."""

import asyncio
import os
from uuid import uuid4

import pytest

from quadkit.sql.providers.postgres_provider import PostgresProvider
from quadkit.sql.providers.sqlite_provider import SQLiteProvider
from quadkit.workflow.config import GraphConfig
from quadkit.workflow.exceptions import HumanInputRequiredError, WorkflowStateError
from quadkit.workflow.execution.pause_single_use import (
    SingleUseDatabasePauseCheckpointStore,
)
from quadkit.workflow.graph.edge import WorkflowEdge
from quadkit.workflow.graph.engine import WorkflowEngine
from quadkit.workflow.nodes.human_node import HumanNode

# Only the PostgreSQL scenarios need an external service. The SQLite
# scenarios exercise the same store (atomic one-time claims, cancellation
# fencing, acknowledgement validation, schema probing) against a real SQL
# engine that ships with the interpreter, so they belong in the default
# suite -- the blanket `integration` marker used to hide 175 lines of
# security-critical code from every gate.
pytestmark = [pytest.mark.asyncio]


def engine(store, effects, entered=None, release=None, *, version=1):
    class After:
        async def execute(self, state):
            effects.append(state["human_response"])
            if entered is not None:
                entered.set()
                await release.wait()
            return {"output": "done"}

    return WorkflowEngine(
        "approval",
        {"ask": HumanNode("ask"), "after": After()},
        [WorkflowEdge(source="ask", target="after")],
        "ask",
        {"after": None},
        config=GraphConfig(node_timeout=0),
        checkpoint_store=store,
        version=version,
    )


def provider(backend, path):
    if backend == "postgres":
        url = os.environ.get("QUADKIT_TEST_POSTGRES_URL")
        if not url:
            pytest.skip("live PostgreSQL required")
        return PostgresProvider(url)
    return SQLiteProvider(str(path))


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("sqlite"),
        pytest.param(
            "postgres",
            marks=[pytest.mark.integration, pytest.mark.requires_postgres],
        ),
    ],
)
async def test_single_claim_fences_competing_resume_and_survives_restart(
    backend, tmp_path
):
    first = provider(backend, tmp_path / "claims.db")
    second = provider(backend, tmp_path / "claims.db")
    table = f"single_pause_{uuid4().hex}"
    await first.connect()
    await second.connect()
    try:
        a = SingleUseDatabasePauseCheckpointStore(first, table)
        b = SingleUseDatabasePauseCheckpointStore(second, table)
        effects, entered, release = [], asyncio.Event(), asyncio.Event()
        creator = engine(a, effects, entered, release)
        with pytest.raises(HumanInputRequiredError) as paused:
            await creator.execute("request")
        checkpoint_id = paused.value.checkpoint_id
        assert checkpoint_id
        with pytest.raises(RuntimeError, match="resume_once"):
            await creator.resume(checkpoint_id, "yes")
        claim_id = uuid4()
        task = asyncio.create_task(
            creator.resume_once(checkpoint_id, "yes", claim_id=claim_id)
        )
        await asyncio.wait_for(entered.wait(), 5)
        with pytest.raises(WorkflowStateError, match="already claimed"):
            await engine(b, effects).resume_once(checkpoint_id, "no", claim_id=uuid4())
        assert effects == ["yes"]
        release.set()
        assert (await task).is_ok()
        after_restart = await b.inspect(checkpoint_id)
        assert after_restart is not None
        assert after_restart.claim_id == claim_id
        with pytest.raises(WorkflowStateError, match="already claimed"):
            await engine(b, effects).resume_once(
                checkpoint_id, "again", claim_id=claim_id
            )
        assert effects == ["yes"]
        with pytest.raises(RuntimeError):
            await b.save({"different": True}, checkpoint_id=checkpoint_id)
        with pytest.raises(RuntimeError, match="cannot be deleted"):
            await b.delete(checkpoint_id)
    finally:
        await first.execute(f"DROP TABLE IF EXISTS {table}")  # noqa: S608 -- generated identifier
        await first.disconnect()
        await second.disconnect()


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("sqlite"),
        pytest.param(
            "postgres",
            marks=[pytest.mark.integration, pytest.mark.requires_postgres],
        ),
    ],
)
async def test_unknown_claim_and_cancelled_claim_are_inspected_not_replayed(
    backend, tmp_path
):
    db = provider(backend, tmp_path / "unknown.db")
    table = f"single_pause_{uuid4().hex}"
    await db.connect()
    try:
        store = SingleUseDatabasePauseCheckpointStore(db, table)
        effects = []
        creator = engine(store, effects)
        with pytest.raises(HumanInputRequiredError) as paused:
            await creator.execute("request")
        checkpoint = paused.value.checkpoint_id
        assert checkpoint
        execute = db.execute

        async def lost(sql, params=None):
            result = await execute(sql, params)
            if sql.startswith("UPDATE"):
                raise OSError("private sql")
            return result

        db.execute = lost
        token = uuid4()
        with pytest.raises(RuntimeError, match="outcome unknown") as exc:
            await creator.resume_once(checkpoint, "yes", claim_id=token)
        assert "private" not in str(exc.value)
        db.execute = execute
        inspection = await store.inspect(checkpoint)
        assert inspection is not None
        assert inspection.claim_id == token
        assert effects == []
        with pytest.raises(WorkflowStateError):
            await creator.resume_once(checkpoint, "yes", claim_id=uuid4())

        with pytest.raises(HumanInputRequiredError) as paused:
            await creator.execute("request2")
        checkpoint = paused.value.checkpoint_id
        entered = asyncio.Event()

        async def swallow(sql, params=None):
            result = await execute(sql, params)
            if sql.startswith("UPDATE"):
                entered.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    return result
            return result

        db.execute = swallow
        token = uuid4()
        task = asyncio.create_task(
            creator.resume_once(checkpoint, "yes", claim_id=token)
        )
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        db.execute = execute
        inspection = await store.inspect(checkpoint)
        assert inspection is not None
        assert inspection.claim_id == token
        assert effects == []
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {table}")  # noqa: S608 -- generated identifier
        await db.disconnect()


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("sqlite"),
        pytest.param(
            "postgres",
            marks=[pytest.mark.integration, pytest.mark.requires_postgres],
        ),
    ],
)
async def test_bad_response_is_rejected_before_claim_and_bad_snapshot_after_claim(
    backend, tmp_path
):
    db = provider(backend, tmp_path / "invalid.db")
    table = f"single_pause_{uuid4().hex}"
    await db.connect()
    try:
        store = SingleUseDatabasePauseCheckpointStore(db, table)
        checkpoint = await store.save(
            {
                "_workflow_name": "approval",
                "_definition_version": 1,
                "_paused_at": "ask",
            }
        )
        workflow = engine(store, [])
        with pytest.raises(ValueError, match="response"):
            await workflow.resume_once(checkpoint, 12, claim_id=uuid4())
        assert (await store.inspect(checkpoint)).claim_id is None
        claim = uuid4()
        with pytest.raises(WorkflowStateError, match="Invalid claimed"):
            await workflow.resume_once(checkpoint, "yes", claim_id=claim)
        assert (await store.inspect(checkpoint)).claim_id == claim
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {table}")  # noqa: S608 -- generated identifier
        await db.disconnect()


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("sqlite"),
        pytest.param(
            "postgres",
            marks=[pytest.mark.integration, pytest.mark.requires_postgres],
        ),
    ],
)
async def test_ambient_and_raw_transactions_rejected_before_claim(backend, tmp_path):
    db = provider(backend, tmp_path / "ambient.db")
    table = f"single_pause_{uuid4().hex}"
    await db.connect()
    try:
        store = SingleUseDatabasePauseCheckpointStore(db, table)
        checkpoint = await store.save({"value": "snapshot"})
        async with db.transaction():
            with pytest.raises(RuntimeError, match="dedicated idle"):
                await store.claim_once(checkpoint, uuid4())
        assert (await store.inspect(checkpoint)).claim_id is None
        raw = db.connection_manager._connection
        if backend == "postgres":
            await raw.execute("BEGIN")
        else:
            await raw.execute("BEGIN")
        try:
            with pytest.raises(RuntimeError, match="dedicated idle"):
                await store.claim_once(checkpoint, uuid4())
        finally:
            if backend == "postgres":
                await raw.execute("ROLLBACK")
            else:
                await raw.rollback()
        assert (await store.inspect(checkpoint)).claim_id is None
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {table}")  # noqa: S608 -- generated identifier
        await db.disconnect()


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("sqlite"),
        pytest.param(
            "postgres",
            marks=[pytest.mark.integration, pytest.mark.requires_postgres],
        ),
    ],
)
async def test_interrupted_post_claim_effect_is_not_automatically_replayed(
    backend, tmp_path
):
    db = provider(backend, tmp_path / "interrupted.db")
    table = f"single_pause_{uuid4().hex}"
    await db.connect()
    try:
        store = SingleUseDatabasePauseCheckpointStore(db, table)
        effects, entered, release = [], asyncio.Event(), asyncio.Event()
        workflow = engine(store, effects, entered, release)
        with pytest.raises(HumanInputRequiredError) as paused:
            await workflow.execute("request")
        checkpoint, claim = paused.value.checkpoint_id, uuid4()
        task = asyncio.create_task(
            workflow.resume_once(checkpoint, "yes", claim_id=claim)
        )
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert effects == ["yes"]
        assert (await store.inspect(checkpoint)).claim_id == claim
        with pytest.raises(WorkflowStateError, match="already claimed"):
            await workflow.resume_once(checkpoint, "yes", claim_id=uuid4())
        assert effects == ["yes"]
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {table}")  # noqa: S608 -- generated identifier
        await db.disconnect()


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("sqlite"),
        pytest.param(
            "postgres",
            marks=[pytest.mark.integration, pytest.mark.requires_postgres],
        ),
    ],
)
async def test_concurrent_independent_claims_have_exactly_one_winner(backend, tmp_path):
    first = provider(backend, tmp_path / "race.db")
    second = provider(backend, tmp_path / "race.db")
    table = f"single_pause_{uuid4().hex}"
    await first.connect()
    await second.connect()
    try:
        left = SingleUseDatabasePauseCheckpointStore(first, table)
        right = SingleUseDatabasePauseCheckpointStore(second, table)
        for index in range(10):
            checkpoint = await left.save({"value": index})
            assert (await right.inspect(checkpoint)).claim_id is None
            claims = [uuid4(), uuid4()]
            results = await asyncio.gather(
                left.claim_once(checkpoint, claims[0]),
                right.claim_once(checkpoint, claims[1]),
            )
            assert sum(value is not None for value in results) == 1
            winner = 0 if results[0] is not None else 1
            assert results[winner] == {"value": index}
            assert (await left.inspect(checkpoint)).claim_id == claims[winner]
    finally:
        await first.execute(f"DROP TABLE IF EXISTS {table}")  # noqa: S608 -- generated identifier
        await first.disconnect()
        await second.disconnect()


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("sqlite"),
        pytest.param(
            "postgres",
            marks=[pytest.mark.integration, pytest.mark.requires_postgres],
        ),
    ],
)
async def test_known_pause_id_reconciles_lost_save_and_never_overwrites(
    backend, tmp_path
):
    from quadkit.workflow.exceptions import NodeExecutionError

    db = provider(backend, tmp_path / "known.db")
    observer = provider(backend, tmp_path / "known.db")
    table = f"single_pause_{uuid4().hex}"
    await db.connect()
    await observer.connect()
    try:
        store = SingleUseDatabasePauseCheckpointStore(db, table)
        inspect = SingleUseDatabasePauseCheckpointStore(observer, table)
        workflow = engine(store, [])
        await store._ensure_schema()
        execute = db.execute
        known = uuid4().hex

        async def lost(sql, params=None):
            result = await execute(sql, params)
            if sql.startswith("INSERT"):
                raise OSError("lost save response")
            return result

        db.execute = lost
        with pytest.raises(NodeExecutionError, match="Failed to persist"):
            await workflow.execute("original", pause_checkpoint_id=known)
        db.execute = execute
        original = await inspect.inspect(known)
        assert original is not None
        assert original.claim_id is None
        assert original.state["input"] == "original"
        with pytest.raises(NodeExecutionError, match="Failed to persist"):
            await workflow.execute("replacement", pause_checkpoint_id=known)
        assert (await inspect.inspect(known)).state == original.state
        assert (
            await engine(inspect, []).resume_once(known, "ok", claim_id=uuid4())
        ).is_ok()
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {table}")  # noqa: S608 -- generated identifier
        await db.disconnect()
        await observer.disconnect()


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("sqlite"),
        pytest.param(
            "postgres",
            marks=[pytest.mark.integration, pytest.mark.requires_postgres],
        ),
    ],
)
async def test_known_pause_id_is_per_execution_and_available_for_next_pause(
    backend, tmp_path
):
    first = provider(backend, tmp_path / "next.db")
    second = provider(backend, tmp_path / "next.db")
    table = f"single_pause_{uuid4().hex}"
    await first.connect()
    await second.connect()
    try:
        a = SingleUseDatabasePauseCheckpointStore(first, table)
        b = SingleUseDatabasePauseCheckpointStore(second, table)
        w = WorkflowEngine(
            "two",
            {
                "first": HumanNode("first", output_key="answer1"),
                "second": HumanNode("second", output_key="answer2"),
            },
            [WorkflowEdge(source="first", target="second")],
            "first",
            {"second": None},
            config=GraphConfig(node_timeout=0),
            checkpoint_store=a,
        )
        one, two = uuid4().hex, uuid4().hex
        with pytest.raises(HumanInputRequiredError) as paused:
            await w.execute("input", pause_checkpoint_id=one)
        assert paused.value.checkpoint_id == one
        with pytest.raises(ValueError, match="checkpoint_id"):
            await w.resume_once(one, "yes", claim_id=uuid4(), pause_checkpoint_id="")
        with pytest.raises(ValueError, match="fresh"):
            await w.resume_once(one, "yes", claim_id=uuid4(), pause_checkpoint_id=one)
        assert (await b.inspect(one)).claim_id is None
        with pytest.raises(HumanInputRequiredError) as paused:
            await w.resume_once(one, "yes", claim_id=uuid4(), pause_checkpoint_id=two)
        assert paused.value.checkpoint_id == two
        assert (await b.inspect(two)).state["answer1"] == "yes"
        assert (await w.resume_once(two, "ok", claim_id=uuid4())).is_ok()
        # IDs are reset on return and do not leak into subsequent executions.
        with pytest.raises(HumanInputRequiredError) as paused:
            await w.execute("another")
        assert paused.value.checkpoint_id not in (one, two)
    finally:
        await first.execute(f"DROP TABLE IF EXISTS {table}")  # noqa: S608 -- generated identifier
        await first.disconnect()
        await second.disconnect()


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("sqlite"),
        pytest.param(
            "postgres",
            marks=[pytest.mark.integration, pytest.mark.requires_postgres],
        ),
    ],
)
async def test_known_pause_ids_are_isolated_between_concurrent_runs(backend, tmp_path):
    first = provider(backend, tmp_path / "parallel-known.db")
    second = provider(backend, tmp_path / "parallel-known.db")
    table = f"single_pause_{uuid4().hex}"
    await first.connect()
    await second.connect()
    try:
        a = SingleUseDatabasePauseCheckpointStore(first, table)
        b = SingleUseDatabasePauseCheckpointStore(second, table)
        # Provision before racing; simultaneous initial DDL is not under test.
        await a._ensure_schema()
        await b._ensure_schema()
        barrier = asyncio.Event()
        entered = 0

        class Synchronize:
            async def execute(self, state):
                nonlocal entered
                entered += 1
                if entered == 2:
                    barrier.set()
                await asyncio.wait_for(barrier.wait(), 5)
                return {}

        def build(store):
            return WorkflowEngine(
                "concurrent",
                {"sync": Synchronize(), "ask": HumanNode("ask")},
                [WorkflowEdge(source="sync", target="ask")],
                "sync",
                {"ask": None},
                config=GraphConfig(node_timeout=0),
                checkpoint_store=store,
            )

        async def run(workflow, message, checkpoint):
            with pytest.raises(HumanInputRequiredError) as paused:
                await workflow.execute(message, pause_checkpoint_id=checkpoint)
            return paused.value.checkpoint_id

        ids = [uuid4().hex, uuid4().hex]
        assert (
            await asyncio.gather(run(build(a), "A", ids[0]), run(build(b), "B", ids[1]))
            == ids
        )
        assert (await a.inspect(ids[0])).state["input"] == "A"
        assert (await b.inspect(ids[1])).state["input"] == "B"
    finally:
        await first.execute(f"DROP TABLE IF EXISTS {table}")  # noqa: S608 -- generated identifier
        await first.disconnect()
        await second.disconnect()


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("sqlite"),
        pytest.param(
            "postgres",
            marks=[pytest.mark.integration, pytest.mark.requires_postgres],
        ),
    ],
)
async def test_known_pause_id_can_be_inspected_after_cancelled_save(backend, tmp_path):
    db = provider(backend, tmp_path / "cancel-known.db")
    table = f"single_pause_{uuid4().hex}"
    await db.connect()
    try:
        store = SingleUseDatabasePauseCheckpointStore(db, table)
        await store._ensure_schema()
        execute, entered = db.execute, asyncio.Event()

        async def swallow(sql, params=None):
            result = await execute(sql, params)
            if sql.startswith("INSERT"):
                entered.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    return result
            return result

        db.execute = swallow
        known = uuid4().hex
        task = asyncio.create_task(
            engine(store, []).execute("input", pause_checkpoint_id=known)
        )
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        db.execute = execute
        result = await store.inspect(known)
        assert result is not None
        assert result.claim_id is None
        assert result.state["input"] == "input"
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {table}")  # noqa: S608 -- generated identifier
        await db.disconnect()


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("sqlite"),
        pytest.param(
            "postgres",
            marks=[pytest.mark.integration, pytest.mark.requires_postgres],
        ),
    ],
)
async def test_known_pause_id_rejects_wrong_save_acknowledgement(backend, tmp_path):
    from quadkit.workflow.exceptions import NodeExecutionError

    db = provider(backend, tmp_path / "bad-ack.db")
    table = f"single_pause_{uuid4().hex}"
    await db.connect()
    try:
        store = SingleUseDatabasePauseCheckpointStore(db, table)
        save = store.save
        known = uuid4().hex

        async def wrong(state, *, checkpoint_id=None):
            await save(state, checkpoint_id=checkpoint_id)
            return uuid4().hex

        store.save = wrong
        with pytest.raises(NodeExecutionError, match="Failed to persist"):
            await engine(store, []).execute("input", pause_checkpoint_id=known)
        assert (await store.inspect(known)).state["input"] == "input"
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {table}")  # noqa: S608 -- generated identifier
        await db.disconnect()


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("sqlite"),
        pytest.param(
            "postgres",
            marks=[pytest.mark.integration, pytest.mark.requires_postgres],
        ),
    ],
)
async def test_pause_inventory_pages_claims_without_loading_snapshots(
    backend, tmp_path
):
    from quadkit.workflow import SingleUsePauseReference

    first = provider(backend, tmp_path / "inventory.db")
    second = provider(backend, tmp_path / "inventory.db")
    table = f"single_pause_{uuid4().hex}"
    await first.connect()
    await second.connect()
    try:
        store = SingleUseDatabasePauseCheckpointStore(first, table)
        reader = SingleUseDatabasePauseCheckpointStore(second, table)
        ids = ["inventory-a", "inventory-b", "inventory-c", "inventory-d"]
        for checkpoint_id in ids:
            await store.save({"secret": "not listed"}, checkpoint_id=checkpoint_id)
        claim = uuid4()
        assert await store.claim_once(ids[1], claim) is not None
        first_page = await reader.list_checkpoints(limit=2)
        assert first_page == [
            SingleUsePauseReference(ids[0], None),
            SingleUsePauseReference(ids[1], claim),
        ]
        assert await reader.list_checkpoints(
            after=first_page[-1].checkpoint_id, limit=2
        ) == [
            SingleUsePauseReference(ids[2], None),
            SingleUsePauseReference(ids[3], None),
        ]
        assert await reader.list_checkpoints(after=ids[-1]) == []
        assert await reader.list_checkpoints(claimed=True) == [
            SingleUsePauseReference(ids[1], claim)
        ]
        assert [
            x.checkpoint_id for x in await reader.list_checkpoints(claimed=False)
        ] == [ids[0], ids[2], ids[3]]
        # Inventory never parses or returns snapshot bodies, even when one is corrupt.
        result = await first.execute(
            store._sql(f"UPDATE {table} SET state_json = ? WHERE checkpoint_id = ?"),  # noqa: S608 -- generated identifier
            ["not json", ids[2]],
        )
        assert result.success
        assert len(await reader.list_checkpoints()) == 4
        with pytest.raises(RuntimeError, match="inspect"):
            await reader.inspect(ids[2])
        for invalid in [0, 101, True, 1.5]:
            with pytest.raises(ValueError, match="limit"):
                await reader.list_checkpoints(limit=invalid)
        with pytest.raises(ValueError, match="claimed"):
            await reader.list_checkpoints(claimed=1)
        with pytest.raises(ValueError, match="checkpoint_id"):
            await reader.list_checkpoints(after="")
    finally:
        await first.execute(f"DROP TABLE IF EXISTS {table}")  # noqa: S608 -- generated identifier
        await first.disconnect()
        await second.disconnect()


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("sqlite"),
        pytest.param(
            "postgres",
            marks=[pytest.mark.integration, pytest.mark.requires_postgres],
        ),
    ],
)
async def test_pause_inventory_recovers_unknown_generated_id_and_rejects_bad_claim(
    backend, tmp_path
):
    first = provider(backend, tmp_path / "lost-inventory.db")
    observer = provider(backend, tmp_path / "lost-inventory.db")
    table = f"single_pause_{uuid4().hex}"
    await first.connect()
    await observer.connect()
    try:
        store = SingleUseDatabasePauseCheckpointStore(first, table)
        reader = SingleUseDatabasePauseCheckpointStore(observer, table)
        await store._ensure_schema()
        execute = first.execute

        async def lost(sql, params=None):
            result = await execute(sql, params)
            if sql.startswith("INSERT"):
                raise OSError("lost generated id")
            return result

        first.execute = lost
        with pytest.raises(RuntimeError, match="outcome unknown"):
            await store.save({"request": "orphan"})
        first.execute = execute
        refs = await reader.list_checkpoints(claimed=False)
        assert len(refs) == 1
        assert (await reader.inspect(refs[0].checkpoint_id)).state[
            "request"
        ] == "orphan"
        await first.execute(
            store._sql(f"UPDATE {table} SET claim_id = ? WHERE checkpoint_id = ?"),  # noqa: S608 -- generated identifier
            ["private invalid claim", refs[0].checkpoint_id],
        )
        with pytest.raises(RuntimeError, match="list single-use") as exc:
            await reader.list_checkpoints()
        assert "private" not in str(exc.value)
    finally:
        await first.execute(f"DROP TABLE IF EXISTS {table}")  # noqa: S608 -- generated identifier
        await first.disconnect()
        await observer.disconnect()


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("sqlite"),
        pytest.param(
            "postgres",
            marks=[pytest.mark.integration, pytest.mark.requires_postgres],
        ),
    ],
)
async def test_pause_inventory_rejects_bad_ack_and_observes_cancellation(
    backend, tmp_path
):
    from quadkit.contracts.data.sql.database import QueryResult

    db = provider(backend, tmp_path / "inventory-ack.db")
    table = f"single_pause_{uuid4().hex}"
    await db.connect()
    try:
        store = SingleUseDatabasePauseCheckpointStore(db, table)
        await store.save({"data": "protected"}, checkpoint_id="one")
        execute_query = db.execute_query

        async def bad(sql, params=None):
            return QueryResult(
                rows=[{"checkpoint_id": "one"}],
                row_count=1,
                execution_time=0.0,
                success=True,
            )

        db.execute_query = bad
        with pytest.raises(RuntimeError, match="list single-use"):
            await store.list_checkpoints()
        entered = asyncio.Event()

        async def swallow(sql, params=None):
            result = await execute_query(sql, params)
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return result

        db.execute_query = swallow
        task = asyncio.create_task(store.list_checkpoints())
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        db.execute_query = execute_query
        assert len(await store.list_checkpoints()) == 1
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {table}")  # noqa: S608 -- generated identifier
        await db.disconnect()


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("sqlite"),
        pytest.param(
            "postgres",
            marks=[pytest.mark.integration, pytest.mark.requires_postgres],
        ),
    ],
)
async def test_existing_table_mode_refuses_missing_and_survives_restart(
    backend, tmp_path
):
    first = provider(backend, tmp_path / "strict_existing.db")
    second = provider(backend, tmp_path / "strict_existing.db")
    table = f"single_pause_{uuid4().hex}"
    await first.connect()
    await second.connect()
    try:
        strict = SingleUseDatabasePauseCheckpointStore(
            first, table, create_if_missing=False
        )
        with pytest.raises(RuntimeError, match="initialize"):
            await strict.inspect("known")
        # A failed read must not have created the table.
        if backend == "sqlite":
            probe = await first.execute_query(
                "SELECT name FROM sqlite_master WHERE name = ?", [table]
            )
        else:
            probe = await first.execute_query(
                "SELECT tablename AS name FROM pg_catalog.pg_tables WHERE schemaname=current_schema() AND tablename=$1",
                [table],
            )
        assert probe.success is True
        assert probe.rows == []
        creator = SingleUseDatabasePauseCheckpointStore(second, table)
        await creator.save({"x": 1}, checkpoint_id="known")
        recovered = await strict.inspect("known")
        assert recovered.state == {"x": 1}
        token = uuid4()
        assert await strict.claim_once("known", token) == {"x": 1}
        restarted = SingleUseDatabasePauseCheckpointStore(
            second, table, create_if_missing=False
        )
        assert (await restarted.inspect("known")).claim_id == token
        await first.execute(f"DROP TABLE {table}")  # noqa: S608 — generated identifier
        # The previously initialized object must not recreate the lost table.
        with pytest.raises(RuntimeError):
            await strict.inspect("known")
        with pytest.raises(RuntimeError, match="initialize"):
            await SingleUseDatabasePauseCheckpointStore(
                first, table, create_if_missing=False
            ).inspect("known")
    finally:
        await first.execute(f"DROP TABLE IF EXISTS {table}")  # noqa: S608 — generated identifier
        await first.disconnect()
        await second.disconnect()


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("sqlite"),
        pytest.param(
            "postgres",
            marks=[pytest.mark.integration, pytest.mark.requires_postgres],
        ),
    ],
)
async def test_existing_table_mode_rejects_missing_columns(backend, tmp_path):
    db = provider(backend, tmp_path / "strict_schema.db")
    table = f"single_pause_{uuid4().hex}"
    await db.connect()
    try:
        await db.execute(f"CREATE TABLE {table} (checkpoint_id TEXT PRIMARY KEY)")  # noqa: S608 — generated identifier
        store = SingleUseDatabasePauseCheckpointStore(
            db, table, create_if_missing=False
        )
        with pytest.raises(RuntimeError, match="initialize") as exc:
            await store.inspect("known")
        assert table not in str(exc.value)
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {table}")  # noqa: S608 — generated identifier
        await db.disconnect()


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("sqlite"),
        pytest.param(
            "postgres",
            marks=[pytest.mark.integration, pytest.mark.requires_postgres],
        ),
    ],
)
async def test_existing_table_probe_observes_swallowed_cancellation(backend, tmp_path):
    db = provider(backend, tmp_path / "strict_cancel.db")
    table = f"single_pause_{uuid4().hex}"
    await db.connect()
    try:
        await SingleUseDatabasePauseCheckpointStore(db, table).save(
            {}, checkpoint_id="known"
        )
        store = SingleUseDatabasePauseCheckpointStore(
            db, table, create_if_missing=False
        )
        original = db.execute_query
        entered = asyncio.Event()

        async def swallowed(sql, params=None):
            result = await original(sql, params)
            if "WHERE 1=0" in sql:
                entered.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    return result
            return result

        db.execute_query = swallowed
        running = asyncio.create_task(store.inspect("known"))
        await asyncio.wait_for(entered.wait(), 5)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        db.execute_query = original
        assert (await store.inspect("known")).state == {}
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {table}")  # noqa: S608 — generated identifier
        await db.disconnect()


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("sqlite"),
        pytest.param(
            "postgres",
            marks=[pytest.mark.integration, pytest.mark.requires_postgres],
        ),
    ],
)
async def test_existing_table_mode_requires_boolean(backend, tmp_path):
    db = provider(backend, tmp_path / "strict_bool.db")
    with pytest.raises(TypeError, match="create_if_missing"):
        SingleUseDatabasePauseCheckpointStore(db, create_if_missing=1)


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("sqlite"),
        pytest.param(
            "postgres",
            marks=[pytest.mark.integration, pytest.mark.requires_postgres],
        ),
    ],
)
async def test_existing_table_probe_rejects_malformed_ack(backend, tmp_path):
    from quadkit.contracts.data.sql.database import QueryResult

    db = provider(backend, tmp_path / "strict_bad_ack.db")
    table = f"single_pause_{uuid4().hex}"
    await db.connect()
    try:
        await SingleUseDatabasePauseCheckpointStore(db, table).save(
            {}, checkpoint_id="known"
        )
        store = SingleUseDatabasePauseCheckpointStore(
            db, table, create_if_missing=False
        )
        original = db.execute_query

        async def malformed(sql, params=None):
            if "WHERE 1=0" in sql:
                return QueryResult(
                    rows=[{"secret": "private"}],
                    row_count=1,
                    execution_time=0,
                    success=True,
                )
            return await original(sql, params)

        db.execute_query = malformed
        with pytest.raises(RuntimeError, match="initialize") as exc:
            await store.inspect("known")
        assert "private" not in str(exc.value)
        db.execute_query = original
        assert (await store.inspect("known")).state == {}
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {table}")  # noqa: S608 — generated identifier
        await db.disconnect()


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("sqlite"),
        pytest.param(
            "postgres",
            marks=[pytest.mark.integration, pytest.mark.requires_postgres],
        ),
    ],
)
async def test_existing_table_probe_cancellation_followed_by_error(backend, tmp_path):
    db = provider(backend, tmp_path / "strict_cancel_error.db")
    table = f"single_pause_{uuid4().hex}"
    await db.connect()
    try:
        await SingleUseDatabasePauseCheckpointStore(db, table).save(
            {}, checkpoint_id="known"
        )
        store = SingleUseDatabasePauseCheckpointStore(
            db, table, create_if_missing=False
        )
        original = db.execute_query
        entered = asyncio.Event()

        async def swallowed(sql, params=None):
            result = await original(sql, params)
            if "WHERE 1=0" in sql:
                entered.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    raise OSError("private") from None
            return result

        db.execute_query = swallowed
        task = asyncio.create_task(store.inspect("known"))
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        db.execute_query = original
        assert (await store.inspect("known")).state == {}
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {table}")  # noqa: S608 — generated identifier
        await db.disconnect()


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("sqlite"),
        pytest.param(
            "postgres",
            marks=[pytest.mark.integration, pytest.mark.requires_postgres],
        ),
    ],
)
async def test_resume_once_expected_validates_then_claims_exact_observation(
    backend, tmp_path
):
    from quadkit.workflow.exceptions import WorkflowVersionMismatchError
    from quadkit.workflow.execution.pause_single_use import SingleUsePauseInspection

    db = provider(backend, tmp_path / "expected_valid.db")
    table = f"single_pause_{uuid4().hex}"
    await db.connect()
    try:
        store = SingleUseDatabasePauseCheckpointStore(db, table)
        effects = []
        worker = engine(store, effects)
        with pytest.raises(HumanInputRequiredError) as paused:
            await worker.execute("request")
        checkpoint = paused.value.checkpoint_id
        expected = await store.inspect(checkpoint)
        with pytest.raises(WorkflowVersionMismatchError):
            await engine(store, effects, version=2).resume_once(
                checkpoint, "yes", claim_id=uuid4(), expected=expected
            )
        assert (await store.inspect(checkpoint)).claim_id is None
        bad_state = dict(expected.state, _history="private invalid")
        with pytest.raises(
            WorkflowStateError, match="Invalid observed workflow checkpoint"
        ):
            await worker.resume_once(
                checkpoint,
                "yes",
                claim_id=uuid4(),
                expected=SingleUsePauseInspection(checkpoint, None, bad_state),
            )
        assert (await store.inspect(checkpoint)).claim_id is None
        with pytest.raises(ValueError, match="unclaimed checkpoint inspection"):
            await worker.resume_once(
                checkpoint,
                "yes",
                claim_id=uuid4(),
                expected=SingleUsePauseInspection("other", None, expected.state),
            )
        token = uuid4()
        assert (
            await worker.resume_once(
                checkpoint, "yes", claim_id=token, expected=expected
            )
        ).is_ok()
        assert effects == ["yes"]
        assert (await store.inspect(checkpoint)).claim_id == token
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {table}")  # noqa: S608 — generated identifier
        await db.disconnect()


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("sqlite"),
        pytest.param(
            "postgres",
            marks=[pytest.mark.integration, pytest.mark.requires_postgres],
        ),
    ],
)
async def test_resume_once_expected_rejects_stale_snapshot_without_consuming(
    backend, tmp_path
):
    from quadkit.workflow.execution.pause_database import _state_to_json

    db = provider(backend, tmp_path / "expected_stale.db")
    table = f"single_pause_{uuid4().hex}"
    await db.connect()
    try:
        store = SingleUseDatabasePauseCheckpointStore(db, table)
        effects = []
        worker = engine(store, effects)
        with pytest.raises(HumanInputRequiredError) as paused:
            await worker.execute("request")
        checkpoint = paused.value.checkpoint_id
        expected = await store.inspect(checkpoint)
        changed = dict(expected.state, input="different")
        await db.execute(
            store._sql(f"UPDATE {table} SET state_json = ? WHERE checkpoint_id = ?"),
            [_state_to_json(changed), checkpoint],
        )  # noqa: S608
        with pytest.raises(WorkflowStateError, match="changed"):
            await worker.resume_once(
                checkpoint, "yes", claim_id=uuid4(), expected=expected
            )
        assert effects == []
        assert (await store.inspect(checkpoint)).claim_id is None
        current = await store.inspect(checkpoint)
        assert (
            await worker.resume_once(
                checkpoint, "yes", claim_id=uuid4(), expected=current
            )
        ).is_ok()
        assert effects == ["yes"]
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {table}")  # noqa: S608 — generated identifier
        await db.disconnect()


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("sqlite"),
        pytest.param(
            "postgres",
            marks=[pytest.mark.integration, pytest.mark.requires_postgres],
        ),
    ],
)
async def test_resume_once_expected_detaches_before_io_and_fences_competitors(
    backend, tmp_path
):
    first = provider(backend, tmp_path / "expected_race.db")
    second = provider(backend, tmp_path / "expected_race.db")
    table = f"single_pause_{uuid4().hex}"
    await first.connect()
    await second.connect()
    try:
        a, b = (
            SingleUseDatabasePauseCheckpointStore(first, table),
            SingleUseDatabasePauseCheckpointStore(second, table),
        )
        effects = []
        wa, wb = engine(a, effects), engine(b, effects)
        with pytest.raises(HumanInputRequiredError) as paused:
            await wa.execute("request")
        checkpoint = paused.value.checkpoint_id
        expected = await a.inspect(checkpoint)
        other_expected = await b.inspect(checkpoint)
        entered, proceed = asyncio.Event(), asyncio.Event()
        original = first.execute

        async def delayed(sql, params=None):
            if sql.startswith("UPDATE"):
                entered.set()
                await proceed.wait()
            return await original(sql, params)

        first.execute = delayed
        run = asyncio.create_task(
            wa.resume_once(checkpoint, "first", claim_id=uuid4(), expected=expected)
        )
        await asyncio.wait_for(entered.wait(), 5)
        expected.state["input"] = "caller changed after start"
        proceed.set()
        assert (await asyncio.wait_for(run, 5)).is_ok()
        with pytest.raises(WorkflowStateError, match="already claimed"):
            await wb.resume_once(
                checkpoint, "second", claim_id=uuid4(), expected=other_expected
            )
        assert effects == ["first"]
    finally:
        await first.execute(f"DROP TABLE IF EXISTS {table}")  # noqa: S608 — generated identifier
        await first.disconnect()
        await second.disconnect()


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("sqlite"),
        pytest.param(
            "postgres",
            marks=[pytest.mark.integration, pytest.mark.requires_postgres],
        ),
    ],
)
async def test_expected_claim_compares_exact_bytes_not_collation(backend, tmp_path):
    from quadkit.workflow.execution.pause_database import _state_to_json

    db = provider(backend, tmp_path / "expected_bytes.db")
    table = f"single_pause_{uuid4().hex}"
    await db.connect()
    try:
        collation = " COLLATE NOCASE" if backend == "sqlite" else ""
        await db.execute(
            f"CREATE TABLE {table} (checkpoint_id TEXT PRIMARY KEY, state_json TEXT{collation} NOT NULL, claim_id TEXT)"
        )  # noqa: S608
        store = SingleUseDatabasePauseCheckpointStore(
            db, table, create_if_missing=False
        )
        await store.save({"value": "ABC"}, checkpoint_id="one")
        expected = await store.inspect("one")
        await db.execute(
            store._sql(f"UPDATE {table} SET state_json = ? WHERE checkpoint_id = ?"),
            [_state_to_json({"value": "abc"}), "one"],
        )  # noqa: S608
        assert await store.claim_once("one", uuid4(), expected=expected) is None
        assert (await store.inspect("one")).claim_id is None
        current = await store.inspect("one")
        assert await store.claim_once("one", uuid4(), expected=current) == {
            "value": "abc"
        }
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {table}")  # noqa: S608 — generated identifier
        await db.disconnect()


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("sqlite"),
        pytest.param(
            "postgres",
            marks=[pytest.mark.integration, pytest.mark.requires_postgres],
        ),
    ],
)
async def test_resume_once_expected_lost_claim_reply_requires_reconciliation(
    backend, tmp_path
):
    db = provider(backend, tmp_path / "expected_unknown.db")
    table = f"single_pause_{uuid4().hex}"
    await db.connect()
    try:
        store = SingleUseDatabasePauseCheckpointStore(db, table)
        effects = []
        worker = engine(store, effects)
        with pytest.raises(HumanInputRequiredError) as paused:
            await worker.execute("request")
        checkpoint = paused.value.checkpoint_id
        expected = await store.inspect(checkpoint)
        original = db.execute

        async def lost(sql, params=None):
            result = await original(sql, params)
            if sql.startswith("UPDATE"):
                raise OSError("private lost reply")
            return result

        db.execute = lost
        claim_id = uuid4()
        with pytest.raises(RuntimeError, match="outcome unknown"):
            await worker.resume_once(
                checkpoint, "yes", claim_id=claim_id, expected=expected
            )
        db.execute = original
        assert (await store.inspect(checkpoint)).claim_id == claim_id
        assert effects == []
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {table}")  # noqa: S608 — generated identifier
        await db.disconnect()


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("sqlite"),
        pytest.param(
            "postgres",
            marks=[pytest.mark.integration, pytest.mark.requires_postgres],
        ),
    ],
)
async def test_resume_once_expected_competing_claimers_have_one_winner(
    backend, tmp_path
):
    first = provider(backend, tmp_path / "expected_competitors.db")
    second = provider(backend, tmp_path / "expected_competitors.db")
    table = f"single_pause_{uuid4().hex}"
    await first.connect()
    await second.connect()
    try:
        a, b = (
            SingleUseDatabasePauseCheckpointStore(first, table),
            SingleUseDatabasePauseCheckpointStore(second, table),
        )
        effects = []
        wa, wb = engine(a, effects), engine(b, effects)
        with pytest.raises(HumanInputRequiredError) as paused:
            await wa.execute("request")
        checkpoint = paused.value.checkpoint_id
        observations = await asyncio.gather(
            a.inspect(checkpoint), b.inspect(checkpoint)
        )
        results = await asyncio.gather(
            wa.resume_once(
                checkpoint, "first", claim_id=uuid4(), expected=observations[0]
            ),
            wb.resume_once(
                checkpoint, "second", claim_id=uuid4(), expected=observations[1]
            ),
            return_exceptions=True,
        )
        successes = [result for result in results if not isinstance(result, Exception)]
        failures = [result for result in results if isinstance(result, Exception)]
        assert len(successes) == 1
        assert len(failures) == 1
        assert successes[0].is_ok()
        assert isinstance(failures[0], WorkflowStateError)
        assert len(effects) == 1
    finally:
        await first.execute(f"DROP TABLE IF EXISTS {table}")  # noqa: S608 — generated identifier
        await first.disconnect()
        await second.disconnect()


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("sqlite"),
        pytest.param(
            "postgres",
            marks=[pytest.mark.integration, pytest.mark.requires_postgres],
        ),
    ],
)
async def test_resume_once_expected_cancelled_after_claim_commit(backend, tmp_path):
    db = provider(backend, tmp_path / "expected_cancel.db")
    table = f"single_pause_{uuid4().hex}"
    await db.connect()
    try:
        store = SingleUseDatabasePauseCheckpointStore(db, table)
        effects = []
        worker = engine(store, effects)
        with pytest.raises(HumanInputRequiredError) as paused:
            await worker.execute("request")
        checkpoint = paused.value.checkpoint_id
        expected = await store.inspect(checkpoint)
        original = db.execute
        entered = asyncio.Event()

        async def swallowed(sql, params=None):
            result = await original(sql, params)
            if sql.startswith("UPDATE"):
                entered.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    return result
            return result

        db.execute = swallowed
        claim_id = uuid4()
        task = asyncio.create_task(
            worker.resume_once(checkpoint, "yes", claim_id=claim_id, expected=expected)
        )
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        db.execute = original
        assert (await store.inspect(checkpoint)).claim_id == claim_id
        assert effects == []
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {table}")  # noqa: S608 — generated identifier
        await db.disconnect()


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("sqlite"),
        pytest.param(
            "postgres",
            marks=[pytest.mark.integration, pytest.mark.requires_postgres],
        ),
    ],
)
async def test_resume_once_expected_refuses_invalid_default_response_key_before_claim(
    backend, tmp_path
):
    db = provider(backend, tmp_path / "expected_key.db")
    table = f"single_pause_{uuid4().hex}"
    await db.connect()
    try:
        store = SingleUseDatabasePauseCheckpointStore(db, table)
        effects = []
        worker = engine(store, effects)
        with pytest.raises(HumanInputRequiredError) as paused:
            await worker.execute("request")
        checkpoint = paused.value.checkpoint_id
        observation = await store.inspect(checkpoint)
        worker._nodes["ask"]._resume_key = "_engine_owned"
        with pytest.raises(ValueError, match="response key"):
            await worker.resume_once(
                checkpoint, "yes", claim_id=uuid4(), expected=observation
            )
        assert (await store.inspect(checkpoint)).claim_id is None
        assert effects == []
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {table}")  # noqa: S608 — generated identifier
        await db.disconnect()


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("sqlite"),
        pytest.param(
            "postgres",
            marks=[pytest.mark.integration, pytest.mark.requires_postgres],
        ),
    ],
)
async def test_expected_claim_refuses_equivalent_noncanonical_json(backend, tmp_path):
    db = provider(backend, tmp_path / "expected_noncanonical.db")
    table = f"single_pause_{uuid4().hex}"
    await db.connect()
    try:
        store = SingleUseDatabasePauseCheckpointStore(db, table)
        await store.save({"value": "ok"}, checkpoint_id="one")
        await db.execute(
            store._sql(f"UPDATE {table} SET state_json = ? WHERE checkpoint_id = ?"),
            ['{ "value" : "ok" }', "one"],
        )  # noqa: S608
        observation = await store.inspect("one")
        assert observation.state == {"value": "ok"}
        assert await store.claim_once("one", uuid4(), expected=observation) is None
        assert (await store.inspect("one")).claim_id is None
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {table}")  # noqa: S608 — generated identifier
        await db.disconnect()


@pytest.mark.integration
@pytest.mark.requires_postgres
async def test_expected_claim_rechecks_postgres_row_after_waiting_for_writer(tmp_path):
    from quadkit.workflow.execution.pause_database import _state_to_json

    first = provider("postgres", tmp_path / "unused1.db")
    second = provider("postgres", tmp_path / "unused2.db")
    table = f"single_pause_{uuid4().hex}"
    await first.connect()
    await second.connect()
    try:
        store = SingleUseDatabasePauseCheckpointStore(first, table)
        await store.save({"value": "before"}, checkpoint_id="one")
        expected = await store.inspect("one")
        writer = second.connection_manager._connection
        reader = first.connection_manager._connection
        tx = writer.transaction()
        await tx.start()
        try:
            await writer.execute(
                f"UPDATE {table} SET state_json=$1 WHERE checkpoint_id=$2",  # noqa: S608 — generated identifier
                _state_to_json({"value": "after"}),
                "one",
            )
            pending = asyncio.create_task(
                store.claim_once("one", uuid4(), expected=expected)
            )

            async def blocked():
                while not await writer.fetchval(
                    "SELECT cardinality(pg_blocking_pids($1)) > 0",
                    reader.get_server_pid(),
                ):
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(blocked(), 5)
            await tx.commit()
            assert await asyncio.wait_for(pending, 5) is None
            observed = await store.inspect("one")
            assert observed.claim_id is None
            assert observed.state == {"value": "after"}
        finally:
            if writer.is_in_transaction():
                await tx.rollback()
    finally:
        await first.execute(f"DROP TABLE IF EXISTS {table}")  # noqa: S608 — generated identifier
        await first.disconnect()
        await second.disconnect()
