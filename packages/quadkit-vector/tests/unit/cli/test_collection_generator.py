"""Rendered-output contract for the vector collection generator.

The ``assert_contributor_generators_render`` harness proves the generator
*produces* a file, but not that the file is *valid* — a rendered module that
references an unimported name (e.g. ``Any`` in a method annotation) still
writes to disk. Under ``from __future__ import annotations`` such a name is a
string, so it survives ``compile()`` too; the defect only surfaces when the
annotation is resolved. This test resolves the annotations, so a missing
import fails the suite instead of shipping to a generated project.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
import typing

from quadkit.vector.cli.generators.collection import VectorCollectionGenerator


def _render(tmp_path: Path, name: str = "demo") -> Path:
    """Generate a collection module and return its path."""
    out = tmp_path / "src" / "vector" / "collections"
    out.mkdir(parents=True, exist_ok=True)
    result = VectorCollectionGenerator(output_dir=out).generate(
        name, output_dir=str(out)
    )
    return Path(result.files_created[0])


def _load(path: Path) -> object:
    """Import the generated module from *path*."""
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_collection_annotations_resolve(tmp_path: Path) -> None:
    """Every method annotation on the generated collection resolves.

    ``get_type_hints`` evaluates the stringified annotations against the
    module globals, so an unimported name (the ``Any`` regression) raises
    ``NameError`` here rather than passing silently.
    """
    module = _load(_render(tmp_path))
    collection_cls = module.DemoCollection
    for method in ("ensure_exists", "upsert"):
        # Raises NameError if an annotation references an unimported name.
        typing.get_type_hints(getattr(collection_cls, method))


def test_any_is_imported_when_used(tmp_path: Path) -> None:
    """If the template annotates with ``Any`` it must import it."""
    source = _render(tmp_path).read_text(encoding="utf-8")
    if "Any" in source:
        assert "from typing import Any" in source


def test_provisioning_calls_the_published_store_protocol(tmp_path: Path) -> None:
    """``ensure_exists`` must do what its docstring says, on the real API.

    It used to be ``_ = store`` — a no-op that left the collection absent —
    and its ``@TODO`` hint named ``has_collection`` and
    ``create_collection(name, dimension=...)``, neither of which exists on
    ``VectorStoreProtocol``. A caller following the module docstring
    ("provisions the collection") would wire a collection that is never
    created.
    """
    source = _render(tmp_path).read_text(encoding="utf-8")
    assert "collection_exists" in source
    assert "create_collection" in source
    assert "CollectionConfig(" in source
    assert "has_collection" not in source
    assert "_ = store" not in source


def test_the_emitted_writer_runs_against_the_in_memory_backend(tmp_path: Path) -> None:
    """Not just "it compiles": provision, write, and read the row back.

    The write path used to call ``store.upsert(name, vectors)``, a signature
    no store in the project has (``VectorStoreProtocol`` has no ``upsert``;
    ``VectorCollectionProtocol.upsert`` takes ``VectorRecord`` rows). The
    emitted module could not write even when called.
    """
    import asyncio

    from quadkit.contracts.data.vector import VectorRecord
    from quadkit.vector.backends.memory import MemoryVectorStore

    module = _load(_render(tmp_path))
    collection = module.DemoCollection()

    async def scenario() -> None:
        store = MemoryVectorStore()
        await store.connect()
        assert not await store.collection_exists(collection.name)

        await collection.ensure_exists(store)
        assert await store.collection_exists(collection.name)
        await collection.ensure_exists(store)  # idempotent

        result = await collection.upsert(
            store,
            [
                VectorRecord(
                    id="row-1",
                    vector=[0.5] * collection.dimension,
                    metadata={"source": "handbook"},
                    content="the text",
                )
            ],
        )
        assert result.upserted_count == 1

        handle = await store.get_collection(collection.name)
        assert await handle.count() == 1

    asyncio.run(scenario())


def test_the_emitted_writer_accepts_the_registered_document_store(tmp_path: Path) -> None:
    """The app registers ``DocumentVectorStoreProtocol``, whose write is ``add``.

    ``upsert`` must reach it, and must still work if the caller holds the
    infrastructure store instead.
    """
    import asyncio

    module = _load(_render(tmp_path))
    collection = module.DemoCollection()

    class DocumentStore:
        """Shape of ``DocumentVectorStoreAdapter``: ``add``, no collection admin."""

        def __init__(self) -> None:
            self.written: list[object] = []

        async def add(self, documents: list[object]) -> tuple[str, list[object]]:
            self.written.extend(documents)
            return "ok", list(documents)

    async def scenario() -> None:
        store = DocumentStore()
        assert await collection.upsert(store, ["doc-1"]) == ("ok", ["doc-1"])
        assert store.written == ["doc-1"]

    asyncio.run(scenario())
