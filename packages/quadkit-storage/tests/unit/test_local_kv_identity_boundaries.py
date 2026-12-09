"""Local KV identity, migration and filesystem boundaries."""

from __future__ import annotations

import pytest

from quadkit.storage.kv.local import LocalStorage


@pytest.mark.asyncio
async def test_distinct_namespaces_and_keys_roundtrip_and_clear(tmp_path):
    store = LocalStorage(tmp_path)
    namespaces = [None, "default", "a/b", "ab", "..", ".", "!", "é", "e\u0301"]
    keys = ["", "a/b", "ab", ".", "..", "x:y", "é"]
    for i, ns in enumerate(namespaces):
        for j, key in enumerate(keys):
            assert await store.set(key, [i, j], ns)
    for i, ns in enumerate(namespaces):
        assert set(await store.list_keys(namespace=ns)) == set(keys)
        for j, key in enumerate(keys):
            assert await store.get(key, ns) == [i, j]
    assert set(await store.list_keys(pattern="a*", namespace="a/b")) == {"a/b", "ab"}
    await store.clear("..")
    assert await store.get("", None) == [0, 0]
    assert await store.get("", ".") == [5, 0]
    assert await store.list_keys(namespace="..") == []


@pytest.mark.asyncio
async def test_legacy_data_not_imported_and_empty_namespace_alias(tmp_path):
    legacy = tmp_path / "default"
    legacy.mkdir()
    (legacy / "key.json").write_text('{"value": "legacy"}')
    store = LocalStorage(tmp_path)
    assert await store.get("key") is None
    assert await store.set("key", None, "")
    assert await store.get("key") is None
    assert await store.exists("key", None)
    await store.clear()
    assert (legacy / "key.json").exists()


@pytest.mark.parametrize(
    "extension", ["", "json", "../json", ".*", ".a/b", ".x\\y", ".é", "." + "a" * 21]
)
def test_invalid_extension_is_rejected(tmp_path, extension):
    with pytest.raises(ValueError, match="file_extension"):
        LocalStorage(tmp_path, file_extension=extension)


@pytest.mark.asyncio
async def test_symlink_namespaces_and_key_are_rejected(tmp_path):
    root = tmp_path / "store"
    store = LocalStorage(root)
    assert await store.set("key", "value", "a")
    ns = store._get_ns_dir("a")
    other = store._get_ns_dir("b")
    try:
        other.symlink_to(ns, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")
    with pytest.raises(ValueError, match="symlink"):
        await store.clear("b")
    assert await store.get("key", "a") == "value"
    path = store._get_file_path("evil", "a")
    outside = tmp_path / "outside"
    outside.write_text('{"value":"secret"}')
    try:
        path.symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")
    with pytest.raises(ValueError, match="symlink"):
        await store.get("evil", "a")
    assert "evil" not in await store.list_keys(namespace="a")
    assert outside.exists()


@pytest.mark.asyncio
async def test_listing_ignores_noncanonical_and_temporary_files(tmp_path):
    store = LocalStorage(tmp_path)
    assert await store.set("a", "value")
    ns = store._get_ns_dir(None)
    for filename in (
        "k61 .json",
        "k6A.json",
        "kff.json",
        "k61.json.tmp",
        ".quadkit-kv-x.tmp",
    ):
        (ns / filename).write_text("{}")
    assert await store.list_keys() == ["a"]
