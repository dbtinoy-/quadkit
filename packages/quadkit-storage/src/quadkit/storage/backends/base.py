"""Base driver class for storage implementations."""

from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
from collections.abc import AsyncGenerator
from datetime import timedelta
import mimetypes
from typing import TYPE_CHECKING, Any

from quadkit.contracts import BlobStoreProtocol
from quadkit.contracts.infra.storage import FileInfo, Uploadable, UploadOptions
from quadkit.storage.exceptions import StorageError
from quadkit.storage.lib.content_type import (
    content_type_matches,
    get_content_type_from_data,
    matches_any,
)

if TYPE_CHECKING:
    from quadkit.contracts.core import HealthCheckResult


_SNIFF_BYTES = 4096


def _read_head(path: Any, limit: int = _SNIFF_BYTES) -> bytes:
    """Read the first *limit* bytes of *path*.

    ``libmagic`` only inspects a signature; reading the whole file to identify
    it would make a 2 GB upload pay for a 4 KB decision. Kept module-level so it
    can run under ``asyncio.to_thread`` without binding a driver.
    """
    with open(path, "rb") as handle:  # noqa: PTH123 — explicit binary read, path is validated by the caller
        return handle.read(limit)


class AbstractDriver(ABC, BlobStoreProtocol):
    """Abstract base class for all storage drivers.

    Provides the canonical interface that every backend (local, S3, GCS, Azure,
    memory) must implement.  Extends the :class:`~quadkit.contracts.BlobStoreProtocol`
    protocol so any :class:`AbstractDriver` subclass satisfies the DI-registered
    contract type.
    """

    @staticmethod
    def _validate_chunk_size(chunk_size: int) -> None:
        """Reject sizes that can silently truncate or trigger unbounded reads."""
        if type(chunk_size) is not int or chunk_size <= 0:
            raise ValueError("chunk_size must be a positive integer")

    def _enforce_upload_policy(
        self,
        *,
        size_bytes: int | None,
        content_type: str,
        sniffed: str | None = None,
    ) -> None:
        """Apply the configured size and MIME policy before an upload proceeds.

        ``StorageConfig.service`` documents ``max_file_size_mb`` and
        ``allowed_mime_types`` as upload validation, and the published
        troubleshooting guide tells operators to raise the size limit when an
        upload is rejected. Nothing enforced either field: they were declared on
        the config model and never read, so a deployment that configured
        ``allowed_mime_types: ["image/png"]`` still accepted ``text/html``.

        The policy lives on the driver because the driver is the only
        component every upload path goes through. Drivers that do not carry a
        ``service`` config (constructed directly in a test or script) skip the
        check rather than silently applying a default the caller never chose --
        but any driver built by the DI provider is configured and therefore
        enforced.

        Args:
            size_bytes: Size of the payload, or ``None`` when the size is not
                known before streaming (chunked / streaming uploads).
            content_type: The MIME type the caller declared, or the one guessed
                from the filename.
            sniffed: MIME type detected from the bytes, when the driver could
                inspect them.

        Raises:
            StorageError: When the upload violates the configured policy.
        """
        policy = getattr(self, "service_config", None)
        if policy is None:
            return

        if size_bytes is not None:
            limit_bytes = policy.max_file_size_mb * 1024 * 1024
            if size_bytes > limit_bytes:
                raise StorageError(
                    f"File exceeds the {policy.max_file_size_mb} MB limit",
                    details={
                        "size_bytes": size_bytes,
                        "max_file_size_mb": policy.max_file_size_mb,
                        "content_type": content_type,
                    },
                    hint=(
                        "Raise StorageConfig.service.max_file_size_mb if this size "
                        "is legitimate, or reject the upload at the edge."
                    ),
                )

        allowed = policy.allowed_mime_types
        declared_ok = matches_any(content_type, allowed)
        sniffed_ok = sniffed is None or matches_any(sniffed, allowed)
        if not declared_ok or not sniffed_ok:
            raise StorageError(
                f"Content type {content_type!r} is not allowed",
                details={
                    "content_type": content_type,
                    "sniffed_content_type": sniffed,
                    "allowed_mime_types": list(allowed),
                },
                hint=(
                    "Add the MIME type to StorageConfig.service.allowed_mime_types, "
                    "or use ['*/*'] to allow any type (not recommended in production)."
                ),
            )

        # A payload whose bytes contradict what the caller declared is the
        # content-type confusion case: it is stored and later served back under
        # the declared type.
        if sniffed is not None and not content_type_matches(sniffed, content_type):
            raise StorageError(
                f"Declared content type {content_type!r} does not match the "
                f"detected type {sniffed!r}",
                details={"content_type": content_type, "sniffed_content_type": sniffed},
                hint=(
                    "Pass the content type the bytes actually are. Storing a "
                    "payload under a type it does not have is how uploads become "
                    "a browser-side injection vector."
                ),
            )

    async def _check_upload_policy_async(
        self,
        *,
        temp_path: Any,
        size_bytes: int,
        content_type: str,
    ) -> None:
        """Sniff the head of an on-disk payload, then enforce the upload policy.

        Sniffing happens off the event loop and only reads the first few
        kilobytes, which is all ``libmagic`` needs. When the sniffer is
        unavailable it returns ``application/octet-stream``, and
        :func:`content_type_matches` treats that as "unidentified" rather than
        "contradictory", so a deployment without ``python-magic`` still gets
        the size and declared-type checks instead of failing every upload.
        """
        head_bytes = await asyncio.to_thread(_read_head, temp_path)
        sniffed = await asyncio.to_thread(get_content_type_from_data, head_bytes)
        self._enforce_upload_policy(
            size_bytes=size_bytes,
            content_type=content_type,
            sniffed=sniffed,
        )

    @staticmethod
    def _resolve_content_type(path: str, options: UploadOptions | None) -> str:
        """Resolve the MIME content type for an upload.

        Returns the explicit content type from *options* when provided;
        otherwise uses :mod:`mimetypes` to guess from the file extension.
        Falls back to ``"application/octet-stream"`` when guessing fails.

        Args:
            path: Destination storage path / key (used for extension guessing).
            options: Optional upload settings that may contain an explicit
                ``content_type``.

        Returns:
            A non-empty MIME type string.
        """
        if options and options.content_type:
            return options.content_type
        guessed, _ = mimetypes.guess_type(path)
        return guessed or "application/octet-stream"

    @staticmethod
    def _normalize_upload_options(
        content_type: UploadOptions | str | None,
        options: dict[str, Any],
    ) -> UploadOptions | None:
        """Normalize the positional options form and keyword options.

        ``UploadOptions`` is accepted as the third argument for parity with
        the public storage contract. Explicit keyword options win when both
        forms provide the same value.
        """
        if content_type is None and not options:
            return None
        if isinstance(content_type, UploadOptions):
            normalized: dict[str, Any] = {
                "content_type": content_type.content_type,
                "public": content_type.public,
                "metadata": content_type.metadata,
                "cache_control": content_type.cache_control,
            }
            normalized.update(options)
            return UploadOptions(**normalized)
        return UploadOptions(content_type=content_type, **options)

    @abstractmethod
    async def upload(
        self,
        path: str,
        data: Uploadable,
        content_type: UploadOptions | str | None = None,
        **options: Any,
    ) -> FileInfo:
        """Upload *data* to *path* and return metadata about the stored file.

        Args:
            path: Destination storage path / key.
            data: File content — bytes, str, BinaryIO, or AsyncIterator[bytes].
            content_type: Optional MIME type override.
            **options: Additional upload options (metadata, public, cache_control, etc.).

        Returns:
            :class:`~quadkit.contracts.infra.storage.FileInfo` with size, ETag, etc.
        """

    @abstractmethod
    async def download(self, path: str) -> bytes:
        """Download the entire file at *path* into memory.

        Args:
            path: Storage path / key.

        Returns:
            Raw file bytes.
        """

    @abstractmethod
    async def stream(
        self,
        path: str,
        chunk_size: int = 8192,
    ) -> AsyncGenerator[bytes, None]:
        """Yield successive *chunk_size* byte chunks from *path*.

        Implementations **must** be async generators (``async def`` with
        ``yield``).  Callers iterate with ``async for chunk in driver.stream(path):``.

        Args:
            path: Storage path / key.
            chunk_size: Size of each yielded chunk in bytes.

        Yields:
            Raw byte chunks.
        """
        raise NotImplementedError
        yield b""  # type: ignore[unreachable]  # pragma: no cover — signature marker

    @abstractmethod
    async def delete(self, path: str) -> None:
        """Delete the file at *path*.

        Args:
            path: Storage path / key.
        """

    @abstractmethod
    async def exists(self, path: str) -> bool:
        """Return ``True`` if *path* exists in the backend.

        Args:
            path: Storage path / key.
        """

    @abstractmethod
    async def info(self, path: str) -> FileInfo:
        """Return metadata for the file at *path*.

        Args:
            path: Storage path / key.

        Returns:
            :class:`~quadkit.contracts.infra.storage.FileInfo`.
        """

    @abstractmethod
    async def list(
        self,
        prefix: str = "",
    ) -> AsyncGenerator[FileInfo, None]:
        """Yield :class:`~quadkit.contracts.infra.storage.FileInfo` for every
        stored file whose key begins with *prefix*.

        Implementations **must** be async generators.  Callers iterate with
        ``async for fi in driver.list(prefix):``.

        Args:
            prefix: Key prefix to filter results.

        Yields:
            :class:`~quadkit.contracts.infra.storage.FileInfo` entries.
        """
        raise NotImplementedError
        yield FileInfo(  # type: ignore[unreachable]  # pragma: no cover — signature marker
            path="",
            size=0,
            content_type="",
            last_modified=__import__("datetime").datetime.min,
        )

    @abstractmethod
    async def get_url(self, path: str) -> str:
        """Return a public URL for *path* (if the backend supports it).

        Args:
            path: Storage path / key.
        """

    @abstractmethod
    async def get_presigned_url(
        self,
        path: str,
        expires_in: timedelta = timedelta(hours=1),
        method: str = "GET",
    ) -> str:
        """Return a short-lived signed URL for *path*.

        Args:
            path: Storage path / key.
            expires_in: Validity window as a :class:`~datetime.timedelta`
                (default one hour).  Different use cases can pass different
                windows — e.g. ``timedelta(minutes=5)`` for secure downloads,
                ``timedelta(hours=24)`` for bulk exports.
            method: HTTP verb the URL permits — ``"GET"`` or ``"PUT"``.
        """

    @abstractmethod
    async def health_check(self, timeout: float = 5.0) -> HealthCheckResult:
        """Perform a lightweight connectivity check against the backend.

        Every concrete driver must implement this so the
        :class:`~quadkit.storage.providers.StorageProvider` can report
        storage health to the framework's health-check system.

        Returns:
            :class:`~quadkit.contracts.types.HealthCheckResult` with status and
            optional latency / error details.
        """

    # ── Optional enrichment methods (D6.1 / D10.1) ───────────────────────
    # These have default implementations so that existing drivers continue to
    # work without change.  Drivers that support these operations natively
    # should override them for better performance.

    async def write_stream(
        self,
        path: str,
        stream: AsyncGenerator[bytes, None],
        options: UploadOptions | None = None,
    ) -> FileInfo:
        """Stream-upload bytes from *stream* to *path*.

        The default implementation buffers the entire stream into memory and
        delegates to :meth:`upload`.  Drivers that support true streaming
        (S3 multipart, GCS resumable) should override this method.

        Args:
            path: Destination storage path / key.
            stream: Async generator that yields raw byte chunks.
            options: Optional upload settings.

        Returns:
            :class:`~quadkit.contracts.infra.storage.FileInfo` for the stored file.
        """
        chunks: list[bytes] = []
        async for chunk in stream:
            chunks.append(chunk)
        ct = options.content_type if options else None
        extra: dict[str, Any] = {}
        if options:
            if options.metadata:
                extra["metadata"] = options.metadata
            if options.public:
                extra["public"] = True
            if options.cache_control:
                extra["cache_control"] = options.cache_control
        return await self.upload(path, b"".join(chunks), ct, **extra)

    async def copy(self, src: str, dst: str) -> FileInfo:
        """Copy the file at *src* to *dst* within the same backend.

        The default implementation downloads and re-uploads the file.
        Drivers that support server-side copy should override this.

        Args:
            src: Source path.
            dst: Destination path.

        Returns:
            :class:`~quadkit.contracts.infra.storage.FileInfo` for the new file.
        """
        data = await self.download(src)
        src_info = await self.info(src)
        return await self.upload(dst, data, src_info.content_type)

    async def move(self, src: str, dst: str) -> FileInfo:
        """Move the file at *src* to *dst* within the same backend.

        Equivalent to :meth:`copy` followed by :meth:`delete`.

        Args:
            src: Source path.
            dst: Destination path.

        Returns:
            :class:`~quadkit.contracts.infra.storage.FileInfo` for the file at its
            new location.
        """
        info = await self.copy(src, dst)
        await self.delete(src)
        return info
