"""MongoDB single-document atomic string state for a dedicated collection.

Requires a replica set, a conforming Motor collection and deployment controls
for primary routing, durability, collection identity and restricted writes.
"""

from __future__ import annotations

from typing import Any

from quadkit.events.exceptions import EventStoreError

__all__ = ["MongoAtomicStringState"]

_MAX_BYTES = 15 * 1024 * 1024
_MAX_KEY_BYTES = 512


def _text(value: Any, name: str, limit: int) -> str:
    if type(value) is not str or (name == "key" and not value):
        raise ValueError(f"{name} must be a valid string")
    try:
        if len(value.encode("utf-8")) > limit:
            raise ValueError(f"{name} is too large")
    except UnicodeEncodeError:
        raise ValueError(f"{name} must be valid UTF-8") from None
    return value


def _ttl(ttl: Any) -> None:
    if ttl is not None:
        raise ValueError("MongoDB atomic state does not support TTL")


class MongoAtomicStringState:
    """Exact string GET/insert/CAS on distinct _id documents.

    Uses linearizable primary reads and majority+journaled writes. Collection
    identity, indexes, roles and failover need external enforcement. A failed or
    cancelled write can already have happened; reconcile before retrying.
    """

    def __init__(self, collection: Any, *, timeout_ms: int = 5000) -> None:
        if type(timeout_ms) is not int or not 1 <= timeout_ms <= 300_000:
            raise ValueError("timeout_ms must be between 1 and 300000")
        from pymongo import ReadPreference
        from pymongo.errors import DuplicateKeyError
        from pymongo.read_concern import ReadConcern
        from pymongo.results import InsertOneResult, UpdateResult
        from pymongo.write_concern import WriteConcern

        self._duplicate_error = DuplicateKeyError
        self._insert_type = InsertOneResult
        self._update_type = UpdateResult
        self._collection = collection.with_options(
            read_preference=ReadPreference.PRIMARY,
            read_concern=ReadConcern("linearizable"),
            write_concern=WriteConcern(w="majority", j=True, wtimeout=timeout_ms),
        )
        self._timeout_ms = timeout_ms

    async def get(self, key: str) -> str | None:
        """Read one exact key on the primary using linearizable read concern."""
        key = _text(key, "key", _MAX_KEY_BYTES)
        try:
            doc = await self._collection.find_one(
                {"_id": key},
                max_time_ms=self._timeout_ms,
                collation={"locale": "simple"},
            )
            if doc is None:
                return None
            if (
                type(doc) is not dict
                or set(doc) != {"_id", "value"}
                or doc["_id"] != key
            ):
                raise ValueError("invalid document")
            return _text(doc["value"], "value", _MAX_BYTES)
        except Exception:  # noqa: BLE001 — documents and driver errors may contain private data
            raise EventStoreError("MongoDB atomic state read failed") from None

    async def set_if_absent(self, key: str, value: str, ttl: int | None = None) -> bool:
        """Atomically insert; duplicate _id must be independently confirmed."""
        key = _text(key, "key", _MAX_KEY_BYTES)
        value = _text(value, "value", _MAX_BYTES)
        _ttl(ttl)
        try:
            result = await self._collection.insert_one({"_id": key, "value": value})
        except self._duplicate_error as exc:
            # Do not treat another unique index's conflict or a collated _id
            # collision as proof that this exact key exists.
            details = exc.details
            if (
                not isinstance(details, dict)
                or details.get("code") != 11000
                or details.get("keyPattern") != {"_id": 1}
                or details.get("keyValue") != {"_id": key}
            ):
                raise EventStoreError(
                    "MongoDB atomic insert failed; outcome unknown"
                ) from None
            if await self.get(key) is None:
                raise EventStoreError(
                    "MongoDB atomic insert conflict is ambiguous"
                ) from None
            return False
        except Exception:  # noqa: BLE001 — acknowledgement can be lost after a write
            raise EventStoreError(
                "MongoDB atomic insert failed; outcome unknown"
            ) from None
        if (
            not isinstance(result, self._insert_type)
            or result.acknowledged is not True
            or type(result.inserted_id) is not str
            or result.inserted_id != key
        ):
            raise EventStoreError(
                "Invalid MongoDB atomic insert acknowledgement; outcome unknown"
            )
        return True

    async def compare_and_set(
        self, key: str, expected: str, value: str, ttl: int | None = None
    ) -> bool:
        """Compare an exact string and replace it atomically, without upsert."""
        key = _text(key, "key", _MAX_KEY_BYTES)
        expected = _text(expected, "expected", _MAX_BYTES)
        value = _text(value, "value", _MAX_BYTES)
        _ttl(ttl)
        try:
            result = await self._collection.replace_one(
                {"_id": key, "value": expected},
                {"_id": key, "value": value},
                upsert=False,
                collation={"locale": "simple"},
            )
            if (
                not isinstance(result, self._update_type)
                or result.acknowledged is not True
            ):
                raise ValueError("invalid acknowledgement")
            matched, modified = result.matched_count, result.modified_count
            if (
                type(matched) is not int
                or type(modified) is not int
                or matched not in (0, 1)
                or modified not in (0, 1)
                or result.upserted_id is not None
                or (matched == 0 and modified != 0)
                or (matched == 1 and expected != value and modified != 1)
            ):
                raise ValueError("invalid acknowledgement")
            return matched == 1
        except Exception:  # noqa: BLE001 — acknowledgement can be lost after a write
            raise EventStoreError(
                "MongoDB atomic CAS failed; outcome unknown"
            ) from None
