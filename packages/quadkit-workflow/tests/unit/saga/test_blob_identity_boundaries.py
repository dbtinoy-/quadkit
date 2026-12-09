"""Offloaded checkpoint identity and content integrity boundaries."""

import asyncio
from datetime import UTC, datetime

import pytest

from quadkit.contracts.workflow.content_checkpoint import (
    ContentCheckpointEntry,
    ContentCheckpointKey,
)
from quadkit.saga.content_addressed import ContentAddressedSaga, ContentAddressedStage
from quadkit.storage.backends.local import LocalDriver
from quadkit.workflow.checkpoint.store_memory import InMemoryContentCheckpointStore


@pytest.mark.asyncio
async def test_real_local_blobs_isolate_tenant_stage_and_configuration(tmp_path):
    store = InMemoryContentCheckpointStore()
    blobs = LocalDriver(str(tmp_path))
    results = {}
    for stage_name, tenant, version in [
        ("../bad|stage", None, "v1"),
        ("../bad|stage", "_global", "v1"),
        ("../bad|stage", "", "v1"),
        ("../bad|stage", None, "v2"),
        ("other", None, "v1"),
    ]:
        identity = (stage_name, tenant, version)

        async def handler(inputs, result=identity):
            return {"value": list(result)}

        saga = ContentAddressedSaga(
            "test", store, blob_store=blobs, tenant_id=tenant, inline_threshold_bytes=1
        )
        stage = ContentAddressedStage(stage_name, handler, version)
        results[identity] = (saga, stage, await saga.run_stage(stage, {}))
    refs = []
    for identity, (saga, stage, expected) in results.items():
        key = ContentCheckpointKey.compute(
            stage.stage_id, identity[1], {}, stage.handler_version, {}
        )
        entry = await store.get(key)
        refs.append(entry.output_blob_ref)
        assert await saga.run_stage(stage, {}) == expected
        assert entry.output_blob_ref.startswith("checkpoints/v2/")
        assert len(entry.output_blob_ref.split("/")) == 4
        assert ".." not in entry.output_blob_ref
    assert len(set(refs)) == len(results)


@pytest.mark.asyncio
async def test_parallel_different_outputs_for_same_key_do_not_overwrite_selected_blob(
    tmp_path,
):
    class FirstWinsStore(InMemoryContentCheckpointStore):
        async def set(self, key, entry):
            if key.as_str() not in self._store:
                await super().set(key, entry)

    store, blobs = FirstWinsStore(), LocalDriver(str(tmp_path))
    barrier, count = asyncio.Event(), 0

    async def handler(inputs):
        nonlocal count
        count += 1
        my_value = count
        if count == 2:
            barrier.set()
        await barrier.wait()
        return {"writer": my_value}

    saga = ContentAddressedSaga(
        "race", store, blob_store=blobs, inline_threshold_bytes=1
    )
    stage = ContentAddressedStage("stage", handler, "v1")
    first, second = await asyncio.gather(
        saga.run_stage(stage, {}), saga.run_stage(stage, {})
    )
    assert {first["writer"], second["writer"]} == {1, 2}
    selected = await saga.run_stage(stage, {})
    key = ContentCheckpointKey.compute("stage", None, {}, "v1", {})
    entry = await store.get(key)
    assert selected in (first, second)
    assert selected == await saga._load_output(entry, key)
    assert len(list((tmp_path / "checkpoints/v2").rglob("*.json"))) == 2


@pytest.mark.asyncio
async def test_legacy_reference_and_changed_content_fail_closed(tmp_path):
    store, blobs = InMemoryContentCheckpointStore(), LocalDriver(str(tmp_path))
    saga = ContentAddressedSaga(
        "test", store, blob_store=blobs, inline_threshold_bytes=1
    )
    key = ContentCheckpointKey.compute("stage", None, {}, "v1", {})
    old = ContentCheckpointEntry(
        None, "checkpoints/stage/_global/legacy.json", datetime.now(UTC), "v1", 10
    )
    with pytest.raises(RuntimeError, match="Invalid checkpoint blob reference"):
        await saga._load_output(old, key)

    async def handler(inputs):
        return {"value": "original"}

    stage = ContentAddressedStage("stage", handler, "v1")
    await saga.run_stage(stage, {})
    entry = await store.get(key)
    other_key = ContentCheckpointKey.compute("stage", "other", {}, "v1", {})
    with pytest.raises(RuntimeError, match="Invalid checkpoint blob reference"):
        await saga._load_output(entry, other_key)
    await blobs.upload(entry.output_blob_ref, b'{"value":"tampered"}')
    with pytest.raises(RuntimeError, match="Invalid checkpoint blob content"):
        await saga.run_stage(stage, {})
