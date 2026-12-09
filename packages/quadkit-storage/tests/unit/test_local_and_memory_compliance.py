"""`LocalDriver` and `MemoryDriver` against the shared `BlobStoreCompliance`.

`packages/quadkit-testing/src/quadkit/testing/compliance/blob_store.py` exists
for exactly this ("for a backend ⇒ the matching compliance suite"), and its
docstring's own example subclasses it with a local driver. In this repository
the only in-package subclass was the MinIO one, which requires a live server --
so the two drivers every local deployment and every test actually uses were
never checked against the contract.

They are checked here. No server, no marker, no skip.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from quadkit.storage.backends.local import LocalDriver
from quadkit.storage.backends.memory import MemoryDriver
from quadkit.storage.config import StorageOperationConfig
from quadkit.testing.compliance import BlobStoreCompliance


class TestLocalDriverCompliance(BlobStoreCompliance):
    """Verify LocalDriver satisfies BlobStoreProtocol."""

    @pytest.fixture(autouse=True)
    def _root(self, tmp_path: Path) -> None:
        """A private root per test, so compliance cases cannot collide."""
        self._root = tmp_path / "store"
        self._root.mkdir()

    async def create_store(self) -> object:
        return LocalDriver(root_dir=str(self._root))


class TestMemoryDriverCompliance(BlobStoreCompliance):
    """Verify MemoryDriver satisfies BlobStoreProtocol."""

    async def create_store(self) -> object:
        return MemoryDriver()


class TestLocalDriverComplianceWithPolicy(BlobStoreCompliance):
    """The same contract must hold with an upload policy configured.

    Enforcement happens on the upload path, which is the path every compliance
    case drives. A backend that satisfies the contract only when nothing is
    configured is not satisfying it in any real deployment -- the DI provider
    always passes a policy.
    """

    @pytest.fixture(autouse=True)
    def _root(self, tmp_path: Path) -> None:
        self._root = tmp_path / "store"
        self._root.mkdir()

    async def create_store(self) -> object:
        return LocalDriver(
            root_dir=str(self._root),
            service_config=StorageOperationConfig(
                allowed_mime_types=["*/*"], max_file_size_mb=64
            ),
        )
