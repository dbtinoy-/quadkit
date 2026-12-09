"""Memory snapshots copy state and enforce retention boundaries."""

from uuid import uuid4

import pytest

from quadkit.events.stores.memory import InMemorySnapshotStore
from quadkit.events.types import Snapshot


def snapshot(aggregate_id, version=1):
    return Snapshot(
        aggregate_id=aggregate_id,
        aggregate_type="Account",
        version=version,
        state={"balance": {"items": [1]}},
        metadata={"tags": [2]},
    )


@pytest.mark.asyncio
async def test_snapshot_input_and_reads_are_independent():
    store, aggregate_id = InMemorySnapshotStore(), uuid4()
    item = snapshot(aggregate_id)
    await store.save_snapshot(item)
    item.state["balance"]["items"].append(9)
    item.metadata["tags"].append(9)
    first = await store.get_latest(str(aggregate_id))
    assert first.state == {"balance": {"items": [1]}}
    assert first.metadata == {"tags": [2]}
    first.state["balance"]["items"].append(4)
    first.metadata["tags"].append(4)
    second = await store.get_by_version(aggregate_id, 1)
    assert second.state == {"balance": {"items": [1]}}
    assert second.metadata == {"tags": [2]}


@pytest.mark.asyncio
async def test_duplicate_version_replaces_and_failed_copy_preserves_snapshot():
    class Uncopyable:
        def __deepcopy__(self, memo):
            raise ValueError("uncopyable")

    store, aggregate_id = InMemorySnapshotStore(), uuid4()
    await store.save_snapshot(snapshot(aggregate_id))
    duplicate = snapshot(aggregate_id)
    duplicate.state["balance"]["items"].append(2)
    await store.save_snapshot(duplicate)
    assert (await store.get_latest(str(aggregate_id))).state["balance"]["items"] == [
        1,
        2,
    ]
    bad = snapshot(aggregate_id, 2)
    bad.state["bad"] = Uncopyable()
    with pytest.raises(ValueError, match="uncopyable"):
        await store.save_snapshot(bad)
    latest = await store.get_latest(str(aggregate_id))
    assert latest.version == 1
    assert latest.state["balance"]["items"] == [1, 2]


@pytest.mark.parametrize("limit", [0, -1, True, 1.5])
def test_invalid_snapshot_capacity_rejected(limit):
    with pytest.raises(ValueError, match="positive integer"):
        InMemorySnapshotStore(limit)


@pytest.mark.asyncio
@pytest.mark.parametrize("keep", [-1, True, 1.5])
async def test_invalid_keep_count_never_deletes(keep):
    store, aggregate_id = InMemorySnapshotStore(), uuid4()
    await store.save_snapshot(snapshot(aggregate_id))
    with pytest.raises(ValueError, match="non-negative"):
        await store.delete_old_snapshots(aggregate_id, keep)
    assert await store.get_latest(str(aggregate_id)) is not None


@pytest.mark.asyncio
async def test_zero_keep_removes_all():
    store, aggregate_id = InMemorySnapshotStore(), uuid4()
    await store.save_snapshot(snapshot(aggregate_id))
    await store.save_snapshot(snapshot(aggregate_id, 2))
    assert await store.delete_old_snapshots(aggregate_id, 0) == 2
    assert await store.get_latest(str(aggregate_id)) is None
