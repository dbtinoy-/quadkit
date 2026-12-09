"""BulkOperation engine for batched, concurrency-controlled execution."""

from __future__ import annotations

import asyncio
from copy import deepcopy
import hashlib
import math
import time
from typing import (
    TYPE_CHECKING,
    Any,
    Generic,
    cast,
)

from quadkit import serialization as json
from quadkit.contracts.workflow.content_checkpoint import ContentCheckpointKey
from quadkit.result import Ok

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterable, Awaitable, Callable

    from quadkit.contracts.infra.cache import CacheBackendProtocol
    from quadkit.contracts.infra.resilience import CircuitBreakerProtocol
    from quadkit.workflow.config import BulkOperationConfig

# Type alias used in __init__ signature comments and internal attrs.
# Signature: (processed_count, total_count, message) -> Awaitable[None]
_ProgressHook = "Callable[[int, int, str], Awaitable[None]]"

from quadkit.logging import get_logger, safe_error_type
from quadkit.workflow.bulk.models import (
    BulkBatchResult,
    BulkItemError,
    BulkOperationCancelledError,
    BulkOperationError,
    BulkOperationMetrics,
    BulkOperationState,
    BulkOperationTimeoutError,
    R,
    T,
)

_CHECKPOINT_KEY_PREFIX = "quadkit:workflow:bulk:checkpoint:"
_CHECKPOINT_TTL = 86400  # 24 hours
_CHECKPOINT_FORMAT = "quadkit-bulk-v2"


def _checkpoint_text(value: object, field: str) -> str:
    if type(value) is not str or not value:
        raise BulkOperationError(f"{field} must be a nonempty string")
    try:
        encoded = value.encode("utf-8")
    except UnicodeError:
        raise BulkOperationError(f"{field} must be valid UTF-8") from None
    if len(encoded) > 512:
        raise BulkOperationError(f"{field} is too long")
    return value


def _checkpoint_identity(
    operation_id: str, version: str, items: list[Any], batch_size: int
) -> dict[str, str]:
    key = ContentCheckpointKey.compute(
        stage_id="quadkit.workflow.bulk",
        tenant_id=None,
        inputs={"items": items},
        stage_handler_version=version,
        config_affecting_output={"batch_size": batch_size},
    )
    return {
        "operation": hashlib.sha256(
            b"quadkit-bulk-operation-v2\0" + operation_id.encode("utf-8")
        ).hexdigest(),
        "inputs": key.input_hash.hex(),
        "configuration": key.config_hash.hex(),
    }


logger = get_logger(__name__)


class BulkOperation(Generic[T, R]):
    """Manages bulk operations with batching, concurrency control, and error handling."""

    def __init__(
        self,
        config: BulkOperationConfig | None = None,
        processor: Callable[[list[T]], Awaitable[list[R]]] | None = None,
        circuit_breaker: CircuitBreakerProtocol | None = None,
        checkpoint_store: CacheBackendProtocol | None = None,
        *,
        on_progress: Callable[[int, int, str], Awaitable[None]] | None = None,
        on_complete: Callable[[int, int, str], Awaitable[None]] | None = None,
        on_error: Callable[[int, int, str], Awaitable[None]] | None = None,
    ) -> None:
        from quadkit.workflow.config import (
            BulkOperationConfig as _BulkOperationConfig,
        )

        self.config = config or _BulkOperationConfig()
        self.processor = processor
        self._execution_processor = processor
        self._state = BulkOperationState.PENDING
        self._metrics = BulkOperationMetrics()
        self._capture_execution_config()
        self._checkpoint_lock = asyncio.Lock()
        self._circuit_breaker: CircuitBreakerProtocol | None = circuit_breaker
        self._checkpoint_store: CacheBackendProtocol | None = checkpoint_store
        self._cancelled = False
        self._allow_variable_results: bool = False
        self._progress_callbacks: list[
            Callable[[BulkOperationMetrics], Awaitable[None]]
        ] = []
        # Lifecycle hooks: (processed_count, total_count, message) -> Awaitable[None]
        self._on_progress = on_progress
        self._on_complete = on_complete
        self._on_error = on_error

    def _capture_execution_config(self) -> None:
        """Validate and freeze settings which affect a running operation."""
        config = self.config
        for name in ("batch_size", "max_concurrency", "retry_attempts"):
            value = getattr(config, name)
            minimum = 0 if name == "retry_attempts" else 1
            if type(value) is not int or value < minimum:
                raise BulkOperationError(f"Invalid bulk {name}")
        numeric: dict[str, float] = {}
        for name in ("timeout", "retry_delay"):
            value = getattr(config, name)
            try:
                if type(value) not in (int, float):
                    raise TypeError("invalid type")
                number = float(value)
                if not math.isfinite(number) or (
                    number <= 0 if name == "timeout" else number < 0
                ):
                    raise ValueError("invalid value")
                numeric[name] = number
            except (TypeError, ValueError, OverflowError):
                raise BulkOperationError(f"Invalid bulk {name}") from None
        self._batch_size = config.batch_size
        self._retry_attempts = config.retry_attempts
        self._retry_delay = numeric["retry_delay"]
        self._timeout = numeric["timeout"]
        self._semaphore = asyncio.Semaphore(config.max_concurrency)

    @property
    def state(self) -> BulkOperationState:
        """Get the current operation state."""
        return self._state

    @property
    def metrics(self) -> BulkOperationMetrics:
        """Get operation metrics."""
        return self._metrics

    def add_progress_callback(
        self,
        callback: Callable[[BulkOperationMetrics], Awaitable[None]],
    ) -> None:
        """Add a progress tracking callback."""
        self._progress_callbacks.append(callback)

    async def _notify_progress(self) -> None:
        """Notify all progress callbacks."""
        if self.config.enable_progress_tracking and self._progress_callbacks:
            tasks = [callback(self._metrics) for callback in self._progress_callbacks]
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _fire_hook(
        self,
        hook: Callable[[int, int, str], Awaitable[None]] | None,
        message: str,
    ) -> None:
        """Fire a single lifecycle hook if it is registered.

        Errors raised by the hook are logged and swallowed so that a
        misbehaving callback never aborts the bulk operation itself.

        Args:
            hook: The callback to invoke, or ``None`` (no-op).
            message: Human-readable status message passed to the hook.
        """
        if hook is None:
            return
        try:
            await hook(
                self._metrics.processed_items,
                self._metrics.total_items,
                message,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "bulk.hook_error",
                error_type=safe_error_type(exc),
            )

    def _chunk_items(self, items: list[T]) -> list[list[T]]:
        """Chunk items into batches."""
        return [
            items[i : i + self._batch_size]
            for i in range(0, len(items), self._batch_size)
        ]

    def _validate_batch_result_count(self, batch: list[T], results: list[R]) -> None:
        """Validate that processor returned correct number of results."""
        if hasattr(self, "_allow_variable_results") and self._allow_variable_results:
            return  # Allow variable result counts

        if len(results) != len(batch):
            msg = f"Processor returned {len(results)} results but expected {len(batch)}"
            raise BulkOperationError(msg)

    def _should_retry_batch(self, retry_count: int, max_retries: int) -> bool:
        """Check if batch processing should be retried."""
        return retry_count < max_retries

    def _create_batch_error_info(
        self,
        batch_id: int,
        error: Exception,
        retry_count: int,
        end_time: float,
    ) -> BulkItemError:
        """Create structured error information for a failed batch."""
        return BulkItemError(
            batch_id=batch_id,
            error="Batch processing failed.",
            error_type=safe_error_type(error),
            retry_count=retry_count,
            timestamp=end_time,
        )

    async def _process_batch(
        self,
        batch: list[T],
        batch_id: int,
        retry_count: int = 0,
        *,
        isolate_input: bool = False,
    ) -> BulkBatchResult[T, R]:
        """Process a single batch with retry logic."""
        # Preserve batch membership even if a processor mutates its input list.
        batch = list(batch)
        delay = min(self._retry_delay, self._timeout)
        if delay and retry_count:
            try:
                delay = min(self._timeout, math.ldexp(delay, retry_count))
            except OverflowError:
                delay = self._timeout
        while True:
            if self._cancelled:
                raise BulkOperationCancelledError("Bulk operation was cancelled")
            start_time = time.monotonic()
            try:
                assert self._execution_processor is not None  # noqa: S101
                # A checkpoint identity describes original inputs, not mutations
                # from earlier failed attempts or other batches.
                processor_input = deepcopy(batch) if isolate_input else list(batch)
                if self._circuit_breaker:
                    results = await self._circuit_breaker.call(
                        cast("Callable[..., Any]", self._execution_processor),
                        processor_input,
                    )
                else:
                    results = await self._execution_processor(processor_input)
                end_time = time.monotonic()
                self._validate_batch_result_count(batch, results)
                return BulkBatchResult(
                    batch_id=batch_id,
                    items=batch,
                    results=results,
                    errors=[],
                    start_time=start_time,
                    end_time=end_time,
                    retry_count=retry_count,
                )
            except Exception as error:  # noqa: BLE001 — batch failures become results
                end_time = time.monotonic()
                logger.warning("bulk.batch_failed", error_type=safe_error_type(error))
                error_info = self._create_batch_error_info(
                    batch_id, error, retry_count, end_time
                )
                if not self._should_retry_batch(retry_count, self._retry_attempts):
                    return BulkBatchResult(
                        batch_id=batch_id,
                        items=batch,
                        results=[],
                        errors=[error_info],
                        start_time=start_time,
                        end_time=end_time,
                        retry_count=retry_count,
                    )
                if self._cancelled:
                    raise BulkOperationCancelledError("Bulk operation was cancelled")
                await asyncio.sleep(delay)
                retry_count += 1
                delay = min(self._timeout, delay * 2)

    async def _load_checkpoint(
        self, operation_id: str, batch_count: int, identity: dict[str, str]
    ) -> set[int]:
        """Load validated completed batch IDs; failures never masquerade as misses."""
        if self._checkpoint_store is None:
            return set()
        try:
            response = await self._checkpoint_store.get(
                f"{_CHECKPOINT_KEY_PREFIX}{operation_id}"
            )
            if not isinstance(response, Ok):
                raise TypeError("invalid result")
            raw = response.unwrap()
            if raw is None:
                return set()
            if not isinstance(raw, (str, bytes)):
                raise TypeError("invalid encoding")
            data = json.loads(raw)
            if (
                type(data) is not dict
                or set(data) != {"format", "identity", "completed"}
                or data["format"] != _CHECKPOINT_FORMAT
                or data["identity"] != identity
            ):
                raise ValueError("invalid checkpoint identity")
            completed = data["completed"]
            if type(completed) is not list or any(
                type(item) is not int or item < 0 or item >= batch_count
                for item in completed
            ):
                raise ValueError("invalid checkpoint data")
            if len(set(completed)) != len(completed):
                raise ValueError("duplicate checkpoint data")
            return set(completed)
        except Exception:  # noqa: BLE001 — backend replies and corrupt data may be sensitive
            raise BulkOperationError("Bulk checkpoint load failed") from None

    async def _save_checkpoint(
        self, operation_id: str, completed_ids: set[int], identity: dict[str, str]
    ) -> None:
        """Save completed IDs, validating the backend acknowledgement."""
        if self._checkpoint_store is None:
            return
        try:
            response = await self._checkpoint_store.set(
                f"{_CHECKPOINT_KEY_PREFIX}{operation_id}",
                json.dumps_str(
                    {
                        "format": _CHECKPOINT_FORMAT,
                        "identity": identity,
                        "completed": sorted(completed_ids),
                    }
                ),
                ttl=_CHECKPOINT_TTL,
            )
            if not isinstance(response, Ok) or response.unwrap() is not None:
                raise ValueError("invalid result")
        except Exception:  # noqa: BLE001 — backend failures may contain sensitive data
            raise BulkOperationError("Bulk checkpoint save failed") from None

    async def clear_checkpoint(self, operation_id: str) -> None:
        """Remove a stored checkpoint, failing on invalid acknowledgements."""
        _checkpoint_text(operation_id, "operation_id")
        if self._checkpoint_store is None:
            return
        async with self._checkpoint_lock:
            try:
                response = await self._checkpoint_store.delete(
                    f"{_CHECKPOINT_KEY_PREFIX}{operation_id}"
                )
                if not isinstance(response, Ok) or type(response.unwrap()) is not bool:
                    raise ValueError("invalid result")
            except Exception:  # noqa: BLE001 — backend failures may contain sensitive data
                raise BulkOperationError("Bulk checkpoint delete failed") from None

    async def _process_batch_with_semaphore(
        self,
        batch: list[T],
        batch_id: int,
        operation_id: str | None = None,
        completed_ids: set[int] | None = None,
        checkpoint_identity: dict[str, str] | None = None,
    ) -> BulkBatchResult[T, R]:
        """Process a batch with concurrency control and optional checkpointing."""
        async with self._semaphore:
            if self._cancelled:
                msg = "Bulk operation was cancelled"
                raise BulkOperationCancelledError(msg)

            result = await self._process_batch(
                batch, batch_id, isolate_input=checkpoint_identity is not None
            )
            self._metrics.record_batch_result(result)

            if (
                operation_id is not None
                and completed_ids is not None
                and checkpoint_identity is not None
                and not result.errors
            ):
                async with self._checkpoint_lock:
                    completed_ids.add(batch_id)
                    await self._save_checkpoint(
                        operation_id, completed_ids, checkpoint_identity
                    )

            # Fire the appropriate lifecycle hook.
            if result.errors:
                await self._fire_hook(
                    self._on_error,
                    "A batch failed.",
                )
            else:
                await self._fire_hook(
                    self._on_progress,
                    "A batch was processed.",
                )

            await self._notify_progress()
            return result

    async def execute(
        self,
        items: list[T] | AsyncIterable[T],
        processor: Callable[[list[T]], Awaitable[list[R]]] | None = None,
        operation_id: str | None = None,
        *,
        checkpoint_version: str | None = None,
    ) -> AsyncGenerator[BulkBatchResult[T, R], None]:
        """Execute bulk operation on items.

        Args:
            items: Items to process — either a list or an async iterable.
            processor: Optional processor to override the one set at construction.
            operation_id: Stable identifier used for checkpoint/resume.  If supplied
                and a ``checkpoint_store`` was provided at construction, completed
                batches from a previous interrupted run are automatically skipped.
            checkpoint_version: Required nonempty version of the processor and
                behavior when using checkpointing. Change on semantic changes.
        """
        if self._state != BulkOperationState.PENDING:
            raise BulkOperationError(
                "Bulk operation cannot be started in its current state."
            )

        resolved_processor = processor or self.processor
        if not resolved_processor:
            raise BulkOperationError("No processor function provided")

        if operation_id is not None:
            operation_id = _checkpoint_text(operation_id, "operation_id")
            checkpoint_version = _checkpoint_text(
                checkpoint_version, "checkpoint_version"
            )
            if self._checkpoint_store is None:
                raise BulkOperationError(
                    "A checkpoint store is required for operation_id"
                )
        elif checkpoint_version is not None:
            raise BulkOperationError("checkpoint_version requires operation_id")

        # Snapshot mutable configuration before any asynchronous input.
        self._capture_execution_config()
        # Reserve the single-use instance before awaiting user-supplied input.
        self.processor = resolved_processor
        self._execution_processor = resolved_processor
        self._state = BulkOperationState.RUNNING
        try:
            if hasattr(items, "__aiter__"):
                collected_items = []
                async for item in items:
                    if self._cancelled:
                        raise BulkOperationCancelledError(
                            "Bulk operation was cancelled"
                        )
                    collected_items.append(item)
            else:
                collected_items = list(items)
            if self._cancelled:
                raise BulkOperationCancelledError("Bulk operation was cancelled")

            identity: dict[str, str] | None = None
            if operation_id is not None and checkpoint_version is not None:
                try:
                    # Validate types before invoking deepcopy on caller-owned objects,
                    # then hash and execute a detached snapshot of the same data.
                    _checkpoint_identity(
                        operation_id,
                        checkpoint_version,
                        collected_items,
                        self._batch_size,
                    )
                    collected_items = deepcopy(collected_items)
                    identity = _checkpoint_identity(
                        operation_id,
                        checkpoint_version,
                        collected_items,
                        self._batch_size,
                    )
                except Exception:  # noqa: BLE001 — invalid input may contain private data
                    raise BulkOperationError("Invalid bulk checkpoint input") from None
            batches = self._chunk_items(collected_items)
            self._metrics.record_start(len(collected_items), len(batches))
            completed_ids: set[int] = (
                await self._load_checkpoint(operation_id, len(batches), identity)
                if operation_id is not None and identity is not None
                else set()
            )
            if self._cancelled:
                raise BulkOperationCancelledError("Bulk operation was cancelled")
            if completed_ids:
                logger.info(
                    "tasks.bulk.resuming",
                    skipping=len(completed_ids),
                    total=len(batches),
                )

            tasks = [
                self._process_batch_with_semaphore(
                    batch,
                    batch_id,
                    operation_id=operation_id,
                    completed_ids=completed_ids if operation_id is not None else None,
                    checkpoint_identity=identity,
                )
                for batch_id, batch in enumerate(batches)
                if batch_id not in completed_ids
            ]
            try:
                results = await asyncio.wait_for(
                    asyncio.gather(*tasks, return_exceptions=True),
                    timeout=self._timeout,
                )
            except TimeoutError:
                raise BulkOperationTimeoutError("Bulk operation timed out.") from None
            if self._cancelled:
                raise BulkOperationCancelledError("Bulk operation was cancelled")
            # A task-level failure (for example, a checkpoint write exception)
            # must not turn into a successful completion with missing results.
            for result in results:
                if isinstance(result, BaseException):
                    if isinstance(result, Exception):
                        self._metrics.record_error(result)
                    raise BulkOperationError(
                        "Bulk operation batch execution failed"
                    ) from None

            for result in results:
                if self._cancelled:
                    raise BulkOperationCancelledError("Bulk operation was cancelled")
                yield cast("BulkBatchResult[T, R]", result)
            if self._cancelled:
                raise BulkOperationCancelledError("Bulk operation was cancelled")
            self._state = BulkOperationState.COMPLETED
            await self._fire_hook(
                self._on_complete,
                f"Operation completed: {self._metrics.processed_items}/{self._metrics.total_items} items processed",
            )

        except BulkOperationTimeoutError:
            self._cancelled = True
            self._state = BulkOperationState.FAILED
            await self._fire_hook(
                self._on_error,
                f"Operation timed out after {self._timeout}s",
            )
            raise BulkOperationTimeoutError("Bulk operation timed out.") from None
        except BulkOperationCancelledError:
            self._state = BulkOperationState.CANCELLED
            await self._fire_hook(self._on_error, "Bulk operation cancelled.")
            raise
        except BaseException:  # noqa: BLE001 — marks the bulk operation FAILED before propagating
            if self._state != BulkOperationState.CANCELLED:
                self._state = BulkOperationState.FAILED
            await self._fire_hook(self._on_error, "Bulk operation failed.")
            raise
        finally:
            self._metrics.record_end()
            await self._notify_progress()

    async def cancel(self) -> None:
        """Request cooperative cancellation without interrupting active processors."""
        if self._state in (BulkOperationState.COMPLETED, BulkOperationState.FAILED):
            return
        self._cancelled = True
        self._state = BulkOperationState.CANCELLED

    async def shutdown(self) -> None:
        """Request cooperative cancellation of the bulk operation.

        This does not wait for or forcibly interrupt active processors.
        """
        if self._state not in (
            BulkOperationState.COMPLETED,
            BulkOperationState.FAILED,
            BulkOperationState.CANCELLED,
        ):
            await self.cancel()

    async def __aenter__(self) -> BulkOperation[T, R]:
        """Enter the async context manager."""
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object,
    ) -> None:
        """Exit the async context manager, shutting down any active operation."""
        await self.shutdown()


__all__ = [
    "BulkOperation",
]
