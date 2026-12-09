"""Local file storage implementation for Quadkit."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
from typing import TYPE_CHECKING, Any

import aiofiles

from quadkit import serialization as json
from quadkit.contracts.infra.storage import StorageBackendProtocol, StorageType
from quadkit.logging import get_logger
from quadkit.storage.kv._ttl import validate_ttl

_RETRY_ATTEMPTS = 10
_RETRY_DELAY_SECONDS = 0.025


def _replace_with_retry(source: Path, target: Path) -> Path:
    """``os.replace`` with a bounded retry on transient ``PermissionError``.

    On Windows the destination may be held open without delete-sharing (AV
    scanners, indexers); a brief bounded retry covers that window. A
    persistent failure re-raises after 10 tries. Kept in sync with
    ``quadkit._atomic.replace_with_retry``; duplicated per package boundary
    on purpose so this package stays independently installable.
    """
    for attempt in range(1, _RETRY_ATTEMPTS + 1):
        try:
            Path(source).replace(Path(target))
            return target
        except PermissionError:
            if attempt >= _RETRY_ATTEMPTS:
                raise
            time.sleep(_RETRY_DELAY_SECONDS)
    raise PermissionError("unreachable: attempts is >= 1")  # pragma: no cover - RET503


if TYPE_CHECKING:
    from quadkit.contracts import HealthCheckResult

logger = get_logger(__name__)
_MISSING = object()


class LocalStorage(StorageBackendProtocol):
    """Local file-based storage implementation with atomic writes."""

    def __init__(
        self,
        base_path: str | Path,
        file_extension: str = ".json",
        pretty_print: bool = False,
    ):
        if not isinstance(file_extension, str) or not re.fullmatch(
            r"\.[A-Za-z0-9_-]{1,20}", file_extension
        ):
            raise ValueError("file_extension must be a simple dot-prefixed suffix")
        self.base_path = Path(base_path)
        self.file_extension = file_extension
        self.pretty_print = pretty_print
        self._connected = False

    @property
    def storage_type(self) -> StorageType:
        return StorageType.FILE

    async def connect(self) -> None:
        """Ensure base path exists."""
        self.base_path.mkdir(parents=True, exist_ok=True)
        self._connected = True

    async def disconnect(self) -> None:
        self._connected = False

    @staticmethod
    def _encode_name(value: str) -> str:
        """Encode identities without stripping characters or allowing paths."""
        if type(value) is not str:
            raise TypeError("key and namespace must be strings")
        return value.encode("utf-8").hex()

    def _get_ns_dir(self, namespace: str | None) -> Path:
        """Return the v2 namespace directory within the configured base."""
        if namespace is None or namespace == "":
            name = "g"
        else:
            name = "n" + self._encode_name(namespace)
        base = self.base_path.resolve()
        ns_dir = base / ".quadkit-kv-v2" / name
        if ns_dir.resolve() != ns_dir:
            raise ValueError("namespace path contains a symlink")
        return ns_dir

    def _get_file_path(self, key: str, namespace: str | None) -> Path:
        path = self._get_ns_dir(namespace) / (
            "k" + self._encode_name(key) + self.file_extension
        )
        if path.is_symlink():
            raise ValueError("key path contains a symlink")
        return path

    async def _read(self, key: str, namespace: str | None) -> Any:
        file_path = self._get_file_path(key, namespace)
        if not file_path.exists():
            return _MISSING

        try:
            async with aiofiles.open(file_path, encoding="utf-8") as f:
                content = await f.read()
            data = json.loads(content)
            expires_at_str = data.get("__expires_at")
            if expires_at_str:
                expires_at = datetime.fromisoformat(expires_at_str)
                if expires_at <= datetime.now(UTC):
                    # Do not unlink a concurrent replacement.
                    return _MISSING
            return data.get("value", _MISSING)
        except (OSError, ValueError, TypeError, AttributeError, KeyError):
            logger.error("Error reading local storage file")
            return _MISSING

    async def get(self, key: str, namespace: str | None = None) -> Any | None:
        value = await self._read(key, namespace)
        return None if value is _MISSING else value

    async def set(
        self,
        key: str,
        value: Any,
        namespace: str | None = None,
        ttl: int | None = None,
    ) -> bool:
        """Persist a value under *key*, optionally with a time-to-live.

        TTL is stored as an ISO-8601 timestamp inside the JSON file and is
        **checked lazily** on each :meth:`get` call — there is no background
        eviction task. Expired files remain on disk until an explicit delete
        or replacement, so a stale read cannot delete a newer concurrent write.

        Args:
            key: Storage key.
            value: JSON-serialisable Python value.
            namespace: Optional namespace (maps to a sub-directory).
            ttl: Seconds until the key expires.  ``None`` means no expiry.

        Returns:
            ``True`` on success, ``False`` on I/O or serialisation error.
        """
        validate_ttl(ttl)
        file_path = self._get_file_path(key, namespace)
        data = {"value": value}
        if ttl is not None:
            expires_at = datetime.now(UTC) + timedelta(seconds=ttl)
            data["__expires_at"] = expires_at.isoformat()

        # Each writer owns a distinct temporary file in the target directory;
        # sharing a fixed .tmp path lets overlapping writers corrupt each other.
        temp_path: Path | None = None
        try:
            file_path.parent.mkdir(parents=True, exist_ok=True)
            content = json.dumps(
                data, indent=2 if self.pretty_print else None, default=str
            )
            fd, temp_name = tempfile.mkstemp(
                prefix=".quadkit-kv-", suffix=".tmp", dir=file_path.parent
            )
            temp_path = Path(temp_name)
            os.close(fd)
            async with aiofiles.open(temp_path, mode="wb") as f:
                await f.write(content)

            _replace_with_retry(temp_path, file_path)
            return True
        except Exception:  # noqa: BLE001 — write boundary returns failure
            logger.error("Error writing local storage file")
            return False
        finally:
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    logger.warning("Could not remove temporary local storage file")

    async def delete(self, key: str, namespace: str | None = None) -> bool:
        file_path = self._get_file_path(key, namespace)
        try:
            if file_path.exists():
                file_path.unlink()
                return True
            return False
        except Exception:  # noqa: BLE001 — delete boundary never raises
            logger.error("Error deleting local storage file")
            return False

    async def exists(self, key: str, namespace: str | None = None) -> bool:
        return await self._read(key, namespace) is not _MISSING

    async def list_keys(
        self,
        pattern: str | None = None,
        namespace: str | None = None,
    ) -> list[str]:
        ns_path = self._get_ns_dir(namespace)
        if not ns_path.exists():
            return []

        import fnmatch

        keys = []
        for file_path in ns_path.iterdir():
            name = file_path.name
            if not name.startswith("k") or not name.endswith(self.file_extension):
                continue
            encoded = name[1 : -len(self.file_extension)]
            try:
                key = bytes.fromhex(encoded).decode("utf-8")
                if key.encode("utf-8").hex() != encoded:
                    continue
            except (ValueError, UnicodeError):
                continue
            if (
                not file_path.is_symlink()
                and file_path.is_file()
                and (pattern is None or fnmatch.fnmatchcase(key, pattern))
            ):
                keys.append(key)
        return keys

    async def clear(self, namespace: str | None = None) -> bool:
        ns_path = self._get_ns_dir(namespace)
        try:
            if ns_path.exists():
                shutil.rmtree(ns_path)
            return True
        except Exception:  # noqa: BLE001 — clear boundary never raises
            logger.error("Error clearing local storage namespace")
            return False

    async def health_check(self, timeout: float = 5.0) -> HealthCheckResult:
        """Check accessibility of the base storage path.

        Performs a lightweight probe: ensures :attr:`base_path` exists and is
        writable.  Does **not** read or write any user data.

        Returns:
            :class:`~quadkit.contracts.HealthCheckResult` reflecting whether
            the underlying filesystem is accessible.
        """
        import time

        from quadkit.contracts import HealthCheckResult, HealthStatus

        start_ns = time.monotonic_ns()
        try:
            self.base_path.mkdir(parents=True, exist_ok=True)
            fd, probe_name = tempfile.mkstemp(
                prefix=".health-probe-", dir=self.base_path
            )
            probe = Path(probe_name)
            try:
                os.close(fd)
            finally:
                probe.unlink(missing_ok=True)
            status = HealthStatus.HEALTHY
            message = "Local KV storage is accessible."
            error: str | None = None
        except OSError as exc:
            status = HealthStatus.UNHEALTHY
            message = "Local KV storage base path is not accessible."
            error = type(exc).__name__

        duration_ms = (time.monotonic_ns() - start_ns) / 1_000_000
        return HealthCheckResult(
            component="local_kv",
            status=status,
            message=message,
            error=error,
            duration_ms=duration_ms,
            details={"base_path": str(self.base_path)},
        )
