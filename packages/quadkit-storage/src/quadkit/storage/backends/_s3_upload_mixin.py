"""S3 upload mixin for S3Driver: single-part and multipart upload logic."""

from __future__ import annotations

import asyncio
import base64
from datetime import UTC, datetime
import hashlib
from typing import Any

# Optional imports
try:
    import botocore.exceptions
except ImportError:
    botocore = None

from quadkit.contracts.infra.storage import FileInfo, Uploadable, UploadOptions
from quadkit.logging import get_logger
from quadkit.storage.backends.base import AbstractDriver
from quadkit.storage.exceptions import StorageError
from quadkit.storage.lib.content_type import get_content_type

logger = get_logger(__name__)


class _S3UploadMixin:
    """Upload mixin: single-part and multipart upload for S3Driver."""

    # Attributes provided by S3Driver at runtime
    bucket: str
    multipart_chunk_size: int
    multipart_threshold: int
    _get_client: Any
    _build_sse_params: Any
    _normalize_path: Any
    _get_file_size: Any
    _normalize_upload_options: Any

    async def _upload_small_file(
        self,
        key: str,
        data: Uploadable,
        options: UploadOptions | None = None,
    ) -> FileInfo:
        """Upload small file using single put_object"""
        # Prepare upload parameters
        put_params: dict[str, Any] = {
            "Bucket": self.bucket,
            "Key": key,
        }

        # Handle different data types
        if isinstance(data, bytes):
            put_params["Body"] = data
        elif isinstance(data, str):
            put_params["Body"] = data.encode("utf-8")
        elif hasattr(data, "read"):  # BinaryIO
            content = data.read()
            if isinstance(content, str):
                content = content.encode("utf-8")
            elif isinstance(content, (bytes, bytearray, memoryview)):
                content = bytes(content)
            else:
                raise ValueError("Unsupported read() return type")
            put_params["Body"] = content
        elif hasattr(data, "__aiter__"):  # AsyncIterator
            # Collect all chunks into memory for small files
            chunks = []
            async for chunk in data:
                if isinstance(chunk, str):
                    chunks.append(chunk.encode("utf-8"))
                elif isinstance(chunk, (bytes, bytearray, memoryview)):
                    chunks.append(bytes(chunk))
                else:
                    raise ValueError("Unsupported stream chunk type")
            put_params["Body"] = b"".join(chunks)
        else:
            raise ValueError(f"Unsupported data type: {type(data)}")

        # Add content type
        content_type = (
            options.content_type
            if options and options.content_type
            else get_content_type(key)
        )
        put_params["ContentType"] = content_type

        # Add metadata
        if options and options.metadata:
            put_params["Metadata"] = options.metadata

        # Add ACL if public
        if options and options.public:
            put_params["ACL"] = "public-read"

        # Add server-side encryption parameters
        put_params.update(self._build_sse_params())

        # Upload
        try:
            response = await (await self._get_client()).put_object(**put_params)
            logger.info("upload: single-part upload complete key=%s", key)

            # Get file info from response
            return FileInfo(
                path=key,
                size=len(put_params["Body"]),
                content_type=content_type,
                last_modified=datetime.now(UTC),  # S3 doesn't return this immediately
                etag=response.get("ETag", ""),
                metadata=options.metadata if options else None,
            )
        except Exception as e:  # noqa: BLE001 — re-raised unless it is the driver error being translated
            if botocore is None or not isinstance(e, botocore.exceptions.ClientError):
                raise
            logger.error(
                "upload: S3 put_object failed key=%s",
                key,
            )
            raise StorageError(
                f"S3 upload failed for {key!r}: {e}",
                details={"bucket": self.bucket, "key": key},
                hint="Check S3 credentials, bucket write permissions, and network connectivity.",
            ) from e

    async def _upload_large_file(
        self,
        key: str,
        data: Uploadable,
        options: UploadOptions | None = None,
    ) -> FileInfo:
        """Upload large file using multipart upload"""
        chunk_size = self.multipart_chunk_size
        if type(chunk_size) is not int or chunk_size <= 0:
            raise ValueError("multipart_chunk_size must be a positive integer")
        # Snapshot the setting so mid-upload changes cannot corrupt assembly.
        # Start multipart upload
        create_params: dict[str, Any] = {
            "Bucket": self.bucket,
            "Key": key,
        }

        # Add content type
        content_type = (
            options.content_type
            if options and options.content_type
            else get_content_type(key)
        )
        create_params["ContentType"] = content_type

        # Add metadata
        if options and options.metadata:
            create_params["Metadata"] = options.metadata

        # Add ACL if public
        if options and options.public:
            create_params["ACL"] = "public-read"

        # Add server-side encryption parameters
        create_params.update(self._build_sse_params())

        try:
            upload_response = await (await self._get_client()).create_multipart_upload(
                **create_params,
            )
            upload_id = upload_response["UploadId"]
            logger.info(
                "upload: multipart upload started key=%s upload_id=%s",
                key,
                upload_id,
            )

            parts: list[dict[str, Any]] = []
            total_size = 0
            pending = bytearray()

            async def upload_part(chunk: bytes) -> None:
                if len(parts) >= 10_000:
                    raise ValueError("Multipart upload exceeds the S3 part limit")
                checksum = base64.b64encode(hashlib.sha256(chunk).digest()).decode()
                number = len(parts) + 1
                response = await (await self._get_client()).upload_part(
                    Bucket=self.bucket,
                    Key=key,
                    UploadId=upload_id,
                    PartNumber=number,
                    Body=chunk,
                    ChecksumSHA256=checksum,
                )
                etag = response["ETag"]
                if not isinstance(etag, str) or not etag:
                    raise ValueError("Invalid multipart part acknowledgement")
                parts.append(
                    {"PartNumber": number, "ETag": etag, "ChecksumSHA256": checksum}
                )

            async def feed(raw: Any) -> None:
                nonlocal total_size
                if isinstance(raw, str):
                    raw = raw.encode("utf-8")
                elif isinstance(raw, (bytes, bytearray, memoryview)):
                    # Producers may reuse buffers after yielding; snapshot now.
                    raw = bytes(raw)
                else:
                    raise ValueError("Unsupported multipart chunk type")
                total_size += len(raw)
                view = memoryview(raw)
                offset = 0
                while offset < len(view):
                    take = min(chunk_size - len(pending), len(view) - offset)
                    pending.extend(view[offset : offset + take])
                    offset += take
                    if len(pending) == chunk_size:
                        await upload_part(bytes(pending))
                        pending.clear()

            if isinstance(data, (bytes, str)):
                await feed(data)
            elif hasattr(data, "read"):
                while True:
                    chunk = data.read(chunk_size)
                    if (
                        isinstance(chunk, (bytes, bytearray, memoryview, str))
                        and len(chunk) == 0
                    ):
                        break
                    await feed(chunk)
            elif hasattr(data, "__aiter__"):
                async for chunk in data:
                    await feed(chunk)
            else:
                raise ValueError("Unsupported multipart data type")

            if pending:
                await upload_part(bytes(pending))
            if not parts:
                # S3 complete requires at least one part. Empty streams are
                # stored using put_object after aborting the known upload.
                await (await self._get_client()).abort_multipart_upload(
                    Bucket=self.bucket, Key=key, UploadId=upload_id
                )
                del upload_id
                return await self._upload_small_file(key, b"", options)

            # Complete multipart upload
            complete_response = await (
                await self._get_client()
            ).complete_multipart_upload(
                Bucket=self.bucket,
                Key=key,
                UploadId=upload_id,
                MultipartUpload={"Parts": parts},
            )

            logger.info(
                "upload: multipart upload complete key=%s parts=%d size=%d",
                key,
                len(parts),
                total_size,
            )

            return FileInfo(
                path=key,
                size=total_size,
                content_type=content_type,
                last_modified=datetime.now(UTC),
                etag=complete_response.get("ETag", ""),
                metadata=options.metadata if options else None,
            )

        except asyncio.CancelledError:
            # Best effort only: a second cancellation, a lost create response,
            # or a failed abort can still leave a server-side multipart upload.
            if "upload_id" in locals():
                try:
                    await (await self._get_client()).abort_multipart_upload(
                        Bucket=self.bucket, Key=key, UploadId=upload_id
                    )
                except Exception:  # noqa: BLE001 — cancelling a multipart upload must not mask the failure that caused it
                    logger.warning("upload: multipart cancellation cleanup failed")
            raise
        except Exception as e:
            if "upload_id" in locals():
                try:
                    await (await self._get_client()).abort_multipart_upload(
                        Bucket=self.bucket, Key=key, UploadId=upload_id
                    )
                except Exception:  # noqa: BLE001 — cancelling a multipart upload must not mask the failure that caused it
                    logger.warning("upload: multipart cleanup failed")
            logger.error("upload: multipart upload failed")
            raise StorageError(
                "Multipart upload failed; outcome may be unknown",
                details={"bucket": self.bucket, "key": key},
                hint="Check network connectivity and reconcile the object before retrying.",
            ) from e

    async def upload(
        self,
        path: str,
        data: Uploadable,
        content_type: UploadOptions | str | None = None,
        **options: Any,
    ) -> FileInfo:
        """Upload data to S3 with automatic multipart upload for large files"""
        key = self._normalize_path(path)

        # Build upload options from the protocol-compatible signature.
        opt = self._normalize_upload_options(content_type, options)

        # Determine file size to choose upload strategy
        file_size = await self._get_file_size(data)

        # Enforce the configured size/MIME policy before the first byte is
        # sent, so a rejected upload never reaches the bucket. ``file_size`` is
        # ``None`` for streams of unknown length; the size check is skipped
        # then, and only the content-type policy applies.
        #
        # ``_enforce_upload_policy`` comes from ``AbstractDriver``. A host that
        # composes this mixin without inheriting the base (the mixin is also
        # usable on its own) has no policy to apply, so the check is skipped
        # rather than raising AttributeError on an upload that used to work.
        enforce = getattr(self, "_enforce_upload_policy", None)
        if enforce is not None:
            enforce(
                size_bytes=file_size,
                content_type=AbstractDriver._resolve_content_type(path, opt),
            )

        # An unknown length streams down the multipart path, which is the
        # safe choice for both a genuinely large object and a small stream we
        # cannot measure first.
        if file_size is not None and file_size < self.multipart_threshold:
            # Small file - single upload
            return await self._upload_small_file(key, data, opt)
        # Large (or unmeasured) file - multipart upload
        return await self._upload_large_file(key, data, opt)
