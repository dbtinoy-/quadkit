"""Threat-model tests for the local driver's path and content handling.

The review's P1 was "security hardening needs explicit guarantees and tests":
the local driver has containment checks, but nothing pinned symlink escape,
traversal variants, metadata tampering, or the upload validation the config
documents.

These tests are written as *attacks*, not as assertions about implementation
details. Each one states what an attacker controls and what must not happen.
Where the driver already refused an input before this file existed, the test is
a regression pin; where it did not, the test is the fix.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from quadkit.storage.backends.local import LocalDriver
from quadkit.storage.config import StorageOperationConfig
from quadkit.storage.exceptions import StorageError


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A storage root with no contents."""
    storage = tmp_path / "store"
    storage.mkdir()
    return storage


@pytest.fixture
def driver(root: Path) -> LocalDriver:
    """A driver over *root* with no upload policy configured."""
    return LocalDriver(root_dir=str(root))


class TestPathTraversalIsRefused:
    """Every spelling of "go up a directory" is refused before touching disk."""

    @pytest.mark.parametrize(
        "attack",
        [
            "../outside.txt",
            "../../etc/passwd",
            "a/../../outside.txt",
            "a/b/../../../outside.txt",
            "..\\..\\windows\\system32\\config",
            "./../outside.txt",
        ],
    )
    async def test_traversal_variants_are_refused(
        self, driver: LocalDriver, attack: str
    ) -> None:
        """A path that escapes the root is rejected, not clamped silently."""
        with pytest.raises(StorageError):
            await driver.upload(attack, b"payload")

    async def test_no_file_is_written_outside_the_root(
        self, driver: LocalDriver, root: Path
    ) -> None:
        """Even a refused upload must not leave a file in the parent directory."""
        with pytest.raises(StorageError):
            await driver.upload("../escaped.txt", b"payload")
        assert not (root.parent / "escaped.txt").exists()


class TestSymlinkEscapeIsRefused:
    """A symlink inside the root cannot be used to reach outside it."""

    async def test_symlinked_directory_is_refused(
        self, driver: LocalDriver, root: Path, tmp_path: Path
    ) -> None:
        """Writing through a symlink that points outside the root is refused."""
        outside = tmp_path / "outside"
        outside.mkdir()
        try:
            (root / "escape").symlink_to(outside)
        except OSError as exc:
            pytest.skip(f"symlinks unavailable: {exc}")

        with pytest.raises(StorageError):
            await driver.upload("escape/secret.txt", b"payload")
        assert not (outside / "secret.txt").exists()

    async def test_symlinked_file_is_refused(
        self, driver: LocalDriver, root: Path, tmp_path: Path
    ) -> None:
        """Writing through a symlinked file that points outside is refused."""
        target = tmp_path / "target.txt"
        target.write_bytes(b"original")
        try:
            (root / "link.txt").symlink_to(target)
        except OSError as exc:
            pytest.skip(f"symlinks unavailable: {exc}")

        with pytest.raises(StorageError):
            await driver.upload("link.txt", b"attacker content")
        assert target.read_bytes() == b"original", (
            "an upload followed a symlink out of the root and overwrote the target"
        )

    async def test_download_through_symlink_is_refused(
        self, driver: LocalDriver, root: Path, tmp_path: Path
    ) -> None:
        """Reading through an escaping symlink is refused too, not just writing."""
        secret = tmp_path / "secret.txt"
        secret.write_bytes(b"SECRET")
        try:
            (root / "leak.txt").symlink_to(secret)
        except OSError as exc:
            pytest.skip(f"symlinks unavailable: {exc}")

        with pytest.raises(StorageError):
            await driver.download("leak.txt")


class TestReservedNamespaceIsProtected:
    """The driver's own metadata namespace cannot be written by a caller."""

    async def test_metadata_dir_cannot_be_written(self, driver: LocalDriver) -> None:
        """A caller cannot forge sidecar metadata by writing into the namespace."""
        with pytest.raises(StorageError):
            await driver.upload(".quadkit-metadata/x.json", b"{}")

    async def test_metadata_path_with_dot_segments_is_refused(
        self, driver: LocalDriver
    ) -> None:
        """Normalization cannot be used to sneak into the metadata namespace."""
        with pytest.raises(StorageError):
            await driver.upload("a/../.quadkit-metadata/x.json", b"{}")


class TestUploadPolicyIsEnforced:
    """`StorageConfig.service` is enforced, not merely declared.

    Both fields were declared on the config model, documented in the published
    configuration table, and referenced by the troubleshooting guide ("raise
    ``max_file_size_mb`` when an upload is rejected") -- but nothing read them.
    A deployment that configured ``allowed_mime_types: ["image/png"]`` still
    accepted ``text/html``.
    """

    async def test_disallowed_content_type_is_refused(self, root: Path) -> None:
        """A type outside the allowlist is rejected."""
        driver = LocalDriver(
            root_dir=str(root),
            service_config=StorageOperationConfig(allowed_mime_types=["image/png"]),
        )
        with pytest.raises(StorageError):
            await driver.upload("x.html", b"<script>", content_type="text/html")

    async def test_refused_upload_leaves_no_file(self, root: Path) -> None:
        """A rejected upload is not readable afterwards."""
        driver = LocalDriver(
            root_dir=str(root),
            service_config=StorageOperationConfig(allowed_mime_types=["image/png"]),
        )
        with pytest.raises(StorageError):
            await driver.upload("x.html", b"<script>", content_type="text/html")
        assert not (root / "x.html").exists()

    async def test_refused_upload_leaves_no_temp_file(self, root: Path) -> None:
        """Rejection also cleans up the temp file it was streaming into."""
        driver = LocalDriver(
            root_dir=str(root),
            service_config=StorageOperationConfig(allowed_mime_types=["image/png"]),
        )
        with pytest.raises(StorageError):
            await driver.upload("x.html", b"<script>", content_type="text/html")
        assert list(root.rglob(".upload_*")) == []

    async def test_empty_allowlist_blocks_everything(self, root: Path) -> None:
        """`[]` means "block all", per the config's own description.

        Reading an empty rule set as "no restrictions" would invert the
        documented default and silently open the store.
        """
        driver = LocalDriver(
            root_dir=str(root),
            service_config=StorageOperationConfig(allowed_mime_types=[]),
        )
        with pytest.raises(StorageError):
            await driver.upload("x.png", b"\x89PNG\r\n", content_type="image/png")

    async def test_wildcard_allowlist_permits_anything(self, root: Path) -> None:
        """`['*/*']` is the documented permissive escape hatch."""
        driver = LocalDriver(
            root_dir=str(root),
            service_config=StorageOperationConfig(allowed_mime_types=["*/*"]),
        )
        info = await driver.upload(
            "x.bin", b"anything", content_type="application/x-custom"
        )
        assert info.size == 8

    async def test_oversize_upload_is_refused(self, root: Path) -> None:
        """A payload above `max_file_size_mb` is rejected."""
        driver = LocalDriver(
            root_dir=str(root),
            service_config=StorageOperationConfig(
                allowed_mime_types=["*/*"], max_file_size_mb=1
            ),
        )
        with pytest.raises(StorageError):
            await driver.upload("big.bin", b"x" * (2 * 1024 * 1024))
        assert not (root / "big.bin").exists()

    async def test_upload_at_the_limit_is_accepted(self, root: Path) -> None:
        """The limit is inclusive: a file of exactly the limit passes."""
        driver = LocalDriver(
            root_dir=str(root),
            service_config=StorageOperationConfig(
                allowed_mime_types=["*/*"], max_file_size_mb=1
            ),
        )
        info = await driver.upload("exact.bin", b"x" * (1024 * 1024))
        assert info.size == 1024 * 1024

    async def test_driver_without_policy_is_permissive(
        self, driver: LocalDriver
    ) -> None:
        """A directly constructed driver applies no policy.

        This is deliberate: refusing to construct would break every script and
        test that builds a driver without a config, and silently applying a
        default the caller never chose is worse than no policy at all. The DI
        provider always supplies one, so deployed drivers are enforced.
        """
        info = await driver.upload("anything.bin", b"payload")
        assert info.size == 7


class TestConcurrentUploadsStayIsolated:
    """Two uploads racing on the same path produce exactly one valid file."""

    async def test_concurrent_writes_to_one_path_leave_one_intact_file(
        self, driver: LocalDriver, root: Path
    ) -> None:
        """Atomic rename means a reader never observes a half-written file."""
        payloads = [bytes([i]) * 4096 for i in range(8)]
        await asyncio.gather(*(driver.upload("contended.bin", p) for p in payloads))
        final = (root / "contended.bin").read_bytes()
        assert final in payloads, "the surviving file is not any writer's payload"
        assert len(list(root.rglob(".upload_*"))) == 0
