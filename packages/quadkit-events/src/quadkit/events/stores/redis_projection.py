"""Pure reducer projection with state and cursor in one Redis CAS document.

The reducer must not perform effects; the feed and this projection need
independent deployment, retention, identity and failover controls.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import inspect
from typing import Any
from uuid import UUID

from quadkit.events.exceptions import EventStoreError
from quadkit.events.messages.event import Event
from quadkit.events.stores.redis_atomic import _integer
from quadkit.events.stores.redis_retained import RedisRetainedFeed, RedisRetainedPage
from quadkit.serialization.strict_json import (
    snapshot_json,
    strict_json_dumps,
    strict_json_loads,
)

__all__ = ["RedisProjectionSnapshot", "RedisProjectionStep", "RedisRetainedProjection"]

_FORMAT = "quadkit.retained-redis-projection.v1"


@dataclass(frozen=True)
class RedisProjectionSnapshot:
    """Detached state and its committed feed position for one projection."""

    feed_id: UUID
    projection_id: UUID
    position: int
    state: Any


@dataclass(frozen=True)
class RedisProjectionStep:
    """Result of an advance attempt; false means the observed feed was idle."""

    snapshot: RedisProjectionSnapshot
    processed: bool


class RedisRetainedProjection:
    """Advance a pure synchronous reducer and checkpoint by one atomic CAS.

    The only atomically committed effect is the returned JSON projection state.
    Reducers can execute more than once on contention and must be deterministic,
    effect-free, synchronous and bounded. See the guide for all assumptions.
    """

    _feed_type = RedisRetainedFeed
    _backend_name = "Redis"
    _document_format = _FORMAT
    _key_suffix = "retained-projection-v1"

    def __init__(
        self,
        feed: RedisRetainedFeed,
        store: Any,
        namespace: str,
        projection_id: UUID,
        *,
        max_state_bytes: int = 4_194_304,
        max_attempts: int = 64,
    ) -> None:
        if type(feed) is not self._feed_type:
            raise TypeError(f"feed must be a {self._feed_type.__name__}")
        if type(namespace) is not str or not namespace.strip():
            raise ValueError("namespace must be a nonempty string")
        namespace.encode("utf-8")
        if type(projection_id) is not UUID or projection_id.int == 0:
            raise ValueError("projection_id must be a nonzero UUID")
        if (
            type(max_state_bytes) is not int
            or not 1 <= max_state_bytes <= 64 * 1024 * 1024
        ):
            raise ValueError("max_state_bytes must be between 1 and 67108864")
        if type(max_attempts) is not int or not 1 <= max_attempts <= 1000:
            raise ValueError("max_attempts must be between 1 and 1000")
        if any(
            not callable(getattr(store, name, None))
            for name in ("get", "set_if_absent", "compare_and_set")
        ):
            raise TypeError("Atomic state store capabilities are required")
        self._feed = feed
        self._store = store
        self._key = f"{namespace}:{self._key_suffix}"
        self._projection_id = projection_id
        self._feed_id = feed.feed_id
        self._max_state_bytes = max_state_bytes
        self._max_attempts = max_attempts

    def _encode(self, position: int, state: Any) -> str:
        try:
            encoded = strict_json_dumps(
                {
                    "format": self._document_format,
                    "feed_id": str(self._feed_id),
                    "projection_id": str(self._projection_id),
                    "position": position,
                    "state": state,
                }
            )
            if len(encoded.encode("utf-8")) > self._max_state_bytes:
                raise EventStoreError(
                    f"{self._backend_name} projection exceeds size limit"
                )
            return encoded
        except EventStoreError:
            raise
        except Exception:  # noqa: BLE001 — invalid state may contain private data
            raise EventStoreError(
                f"Invalid {self._backend_name} projection state"
            ) from None

    async def _read(self) -> tuple[str, RedisProjectionSnapshot]:
        try:
            raw = await self._store.get(self._key)
        except Exception:  # noqa: BLE001 — backend errors may contain private data
            raise EventStoreError(
                f"{self._backend_name} projection read failed"
            ) from None
        if raw is None:
            raise EventStoreError(
                f"{self._backend_name} projection is missing; reconciliation required"
            )
        try:
            if type(raw) is not str or len(raw.encode("utf-8")) > self._max_state_bytes:
                raise ValueError("Invalid record")
            data = strict_json_loads(raw)
            if (
                type(data) is not dict
                or set(data)
                != {"format", "feed_id", "projection_id", "position", "state"}
                or data["format"] != self._document_format
                or type(data["feed_id"]) is not str
                or data["feed_id"] != str(self._feed_id)
                or type(data["projection_id"]) is not str
                or data["projection_id"] != str(self._projection_id)
            ):
                raise ValueError("Invalid identity")
            position = _integer(data["position"], "position")
            return raw, RedisProjectionSnapshot(
                self._feed_id, self._projection_id, position, data["state"]
            )
        except Exception:  # noqa: BLE001 — record may contain private data
            raise EventStoreError(
                f"Invalid {self._backend_name} projection or identity"
            ) from None

    async def _write(self, previous: str | None, encoded: str) -> bool:
        try:
            result = (
                await self._store.set_if_absent(self._key, encoded, None)
                if previous is None
                else await self._store.compare_and_set(
                    self._key, previous, encoded, None
                )
            )
        except Exception:  # noqa: BLE001 — failure may follow a committed write
            raise EventStoreError(
                f"{self._backend_name} projection write failed; outcome unknown"
            ) from None
        if type(result) is not bool:
            raise EventStoreError(
                f"Invalid {self._backend_name} projection acknowledgement; outcome unknown"
            )
        return result

    async def _page(self, position: int) -> RedisRetainedPage:
        page = await self._feed.read_page(position, 1)
        if page.feed_id != self._feed_id or page.after_position != position:
            raise EventStoreError(
                f"{self._backend_name} projection feed identity changed"
            )
        return page

    async def initialize(self, initial_state: Any) -> None:
        """Create a new projection at zero; never automatically recreate it."""
        encoded = self._encode(0, initial_state)
        # A missing, corrupted, or wrong-incarnation feed is not a fresh feed.
        await self._page(0)
        if not await self._write(None, encoded):
            raise EventStoreError(f"{self._backend_name} projection already exists")

    async def snapshot(self) -> RedisProjectionSnapshot:
        """Read a detached committed state and validate its feed position."""
        _, snapshot = await self._read()
        await self._page(snapshot.position)
        return snapshot

    async def advance(
        self, reducer: Callable[[Any, Event], Any]
    ) -> RedisProjectionStep:
        """Atomically advance one event, retrying CAS conflicts with fresh state."""
        if not callable(reducer):
            raise TypeError("reducer must be callable")
        for _ in range(self._max_attempts):
            previous, snapshot = await self._read()
            page = await self._page(snapshot.position)
            if not page.events:
                return RedisProjectionStep(snapshot, False)
            event = page.events[0]
            next_position = snapshot.position + 1
            if (
                type(event.sequence_number) is not int
                or event.sequence_number != next_position
            ):
                raise EventStoreError(
                    f"Invalid {self._backend_name} projection feed position"
                )
            try:
                result = reducer(snapshot.state, event)
                if inspect.isawaitable(result):
                    if inspect.iscoroutine(result):
                        result.close()
                    raise TypeError("Reducer must be synchronous")
                state = snapshot_json(result)
            except Exception:  # noqa: BLE001 — reducer errors can expose private state
                raise EventStoreError(
                    f"{self._backend_name} projection reducer failed"
                ) from None
            encoded = self._encode(next_position, state)
            if await self._write(previous, encoded):
                return RedisProjectionStep(
                    RedisProjectionSnapshot(
                        self._feed_id, self._projection_id, next_position, state
                    ),
                    True,
                )
        raise EventStoreError(
            f"{self._backend_name} projection contention limit exceeded"
        )
