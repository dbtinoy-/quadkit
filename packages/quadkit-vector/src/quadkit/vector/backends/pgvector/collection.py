"""pgvector collection implementation."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
import uuid

from quadkit.contracts.data.identifiers import validate_identifier
from quadkit.contracts.data.vector import (
    DeleteResult,
    DistanceMetric,
    SearchQuery,
    SearchResult,
    UpsertResult,
    VectorRecord,
)
from quadkit.serialization.backends.json import loads
from quadkit.vector.backends.base import BaseVectorCollection
from quadkit.vector.exceptions import VectorError

if TYPE_CHECKING:
    from quadkit.contracts.data import DatabaseProviderProtocol
    from quadkit.contracts.data.vector.filters import MetadataFilter


# asyncpg limits a statement to 32767 arguments; each row needs four.
_MAX_UPSERT_RECORDS = 8191


def _require_success(result: Any, operation: str, *, legacy_read: bool = False) -> None:
    # Older read adapters can return plain lists, which cannot report failure.
    # Writes must explicitly acknowledge success; a missing status is unknown.
    if legacy_read and isinstance(result, list):
        return
    if getattr(result, "success", None) is not True:
        raise VectorError(f"pgvector {operation} failed")


class PgVectorCollection(BaseVectorCollection):
    """PostgreSQL vector collection implementation."""

    def __init__(
        self,
        provider: DatabaseProviderProtocol,
        name: str,
        dimension: int,
        distance_metric: DistanceMetric,
    ):
        super().__init__(name, dimension, distance_metric)
        validate_identifier(name)
        self._provider = provider

    async def upsert(self, records: list[VectorRecord]) -> UpsertResult:
        if not records:
            return UpsertResult(upserted_count=0)

        if len(records) > _MAX_UPSERT_RECORDS:
            raise ValueError("pgvector upsert batch exceeds 8191 records")
        ids = [record.id for record in records]
        if len(set(ids)) != len(ids):
            raise ValueError("pgvector upsert batch contains duplicate IDs")

        # Use the provider's write path so both the raw driver and the facade
        # participate in their managed transaction. One statement keeps a batch
        # atomic without creating an independent scoped connection.
        values = ", ".join(
            f"(${i}, ${i + 1}::vector, ${i + 2}::jsonb, ${i + 3})"
            for i in range(1, len(records) * 4 + 1, 4)
        )
        sql = (
            f'INSERT INTO "{self.name}" (id, embedding, metadata, content) '  # noqa: S608 -- name validated by BaseVectorCollection
            f"VALUES {values} "
            "ON CONFLICT (id) DO UPDATE SET "
            "embedding = EXCLUDED.embedding, "
            "metadata = EXCLUDED.metadata, "
            "content = EXCLUDED.content"
        )
        args: list[Any] = []
        for record in records:
            args.extend(
                (record.id, str(record.vector), record.metadata, record.content)
            )
        try:
            result = await self._provider.execute(sql, args)
        except Exception:  # noqa: BLE001 -- redact provider text at the write boundary
            raise VectorError("pgvector upsert failed") from None
        count = getattr(result, "row_count", None)
        if (
            getattr(result, "success", None) is not True
            or type(count) is not int
            or count != len(records)
        ):
            raise VectorError("pgvector upsert failed or affected an unexpected count")
        return UpsertResult(upserted_count=len(records))

    async def upsert_scoped(
        self, record: VectorRecord, owner_id: str, namespace: str
    ) -> UpsertResult:
        """Upsert one record only if an existing ID has the exact JSON scope.

        This is a cooperative write condition, not authorization: other SQL
        and unscoped collection APIs can bypass it. Zero affected rows is a
        conflict or unknown outcome, and is reported as an error.
        """
        metadata = dict(record.metadata)
        if (
            not isinstance(record.id, str)
            or not record.id
            or not isinstance(owner_id, str)
            or not isinstance(namespace, str)
            or metadata.get("owner_id") != owner_id
            or metadata.get("collection") != namespace
        ):
            raise ValueError("Invalid scoped vector record")
        sql = (
            f'INSERT INTO "{self.name}" AS current_record '  # noqa: S608 -- validated identifier
            "(id, embedding, metadata, content) VALUES ($1, $2::vector, $3::jsonb, $4) "
            "ON CONFLICT (id) DO UPDATE SET embedding = EXCLUDED.embedding, "
            "metadata = EXCLUDED.metadata, content = EXCLUDED.content "
            "WHERE current_record.metadata -> 'owner_id' = to_jsonb($5::text) "
            "AND current_record.metadata -> 'collection' = to_jsonb($6::text)"
        )
        try:
            result = await self._provider.execute(
                sql,
                [
                    record.id,
                    str(record.vector),
                    metadata,
                    record.content,
                    owner_id,
                    namespace,
                ],
            )
        except Exception:  # noqa: BLE001 -- redact provider errors
            raise VectorError("pgvector scoped upsert failed") from None
        count = getattr(result, "row_count", None)
        if (
            getattr(result, "success", None) is not True
            or type(count) is not int
            or count != 1
        ):
            raise VectorError("pgvector scoped upsert failed or conflicted")
        return UpsertResult(upserted_count=1)

    async def insert_scoped_generation(
        self, record: VectorRecord, owner_id: str, namespace: str
    ) -> bool:
        """Insert only if the global ID is absent; this is not authorization."""
        metadata = self._generation_record(record, owner_id, namespace)
        sql = (
            f'INSERT INTO "{self.name}" (id, embedding, metadata, content) '  # noqa: S608 -- validated identifier
            "VALUES ($1, $2::vector, $3::jsonb, $4) ON CONFLICT (id) DO NOTHING"
        )
        return await self._conditional_generation_write(
            sql, [record.id, str(record.vector), metadata, record.content]
        )

    async def replace_scoped_generation(
        self, record: VectorRecord, owner_id: str, namespace: str, expected: str
    ) -> bool:
        """Replace only the exact existing ID, scope and generation."""
        metadata = self._generation_record(record, owner_id, namespace)
        if (
            type(expected) is not str
            or not expected
            or expected == metadata["_quadkit_memory_generation"]
        ):
            raise ValueError("Invalid expected vector generation")
        sql = (
            f'UPDATE "{self.name}" SET embedding=$2::vector, metadata=$3::jsonb, content=$4 '  # noqa: S608 -- validated identifier
            "WHERE id=$1 AND metadata -> 'owner_id' = to_jsonb($5::text) "
            "AND metadata -> 'collection' = to_jsonb($6::text) "
            "AND metadata -> '_quadkit_memory_generation' = to_jsonb($7::text)"
        )
        return await self._conditional_generation_write(
            sql,
            [
                record.id,
                str(record.vector),
                metadata,
                record.content,
                owner_id,
                namespace,
                expected,
            ],
        )

    @staticmethod
    def _generation_record(
        record: VectorRecord, owner_id: str, namespace: str
    ) -> dict[str, Any]:
        metadata = dict(record.metadata)
        if (
            type(record.id) is not str
            or not record.id
            or type(owner_id) is not str
            or not owner_id
            or type(namespace) is not str
            or not namespace
            or metadata.get("owner_id") != owner_id
            or metadata.get("collection") != namespace
            or type(metadata.get("_quadkit_memory_generation")) is not str
            or not metadata["_quadkit_memory_generation"]
        ):
            raise ValueError("Invalid versioned scoped vector record")
        return metadata

    async def _conditional_generation_write(self, sql: str, args: list[Any]) -> bool:
        try:
            result = await self._provider.execute(sql, args)
        except Exception:  # noqa: BLE001 -- redact provider errors
            raise VectorError(
                "pgvector versioned scoped write failed; outcome unknown"
            ) from None
        count = getattr(result, "row_count", None)
        if (
            getattr(result, "success", None) is not True
            or type(count) is not int
            or count not in (0, 1)
        ):
            raise VectorError("pgvector versioned scoped write failed; outcome unknown")
        return count == 1

    async def delete_scoped(
        self, ids: list[str], owner_id: str, namespace: str
    ) -> DeleteResult:
        """Delete only IDs whose stored JSON scope matches in one statement."""
        ids = list(ids)
        if (
            not isinstance(owner_id, str)
            or not isinstance(namespace, str)
            or any(not isinstance(id_, str) or not id_ for id_ in ids)
        ):
            raise ValueError("Invalid scoped vector deletion")
        if not ids:
            return DeleteResult(deleted_count=0)
        sql = (
            f'DELETE FROM "{self.name}" WHERE id = ANY($1::text[]) '  # noqa: S608 -- validated identifier
            "AND metadata -> 'owner_id' = to_jsonb($2::text) "
            "AND metadata -> 'collection' = to_jsonb($3::text)"
        )
        try:
            result = await self._provider.execute(sql, [ids, owner_id, namespace])
        except Exception:  # noqa: BLE001 -- redact provider errors
            raise VectorError("pgvector scoped delete failed") from None
        count = getattr(result, "row_count", None)
        if (
            getattr(result, "success", None) is not True
            or type(count) is not int
            or not 0 <= count <= len(set(ids))
        ):
            raise VectorError(
                "pgvector scoped delete failed or affected an unexpected count"
            )
        return DeleteResult(deleted_count=count)

    async def delete_scoped_versions(
        self, versions: dict[str, str], owner_id: str, namespace: str
    ) -> DeleteResult:
        """Delete only matching scope, ID and per-write JSON generation.

        This conditional operation is cooperative: other APIs and SQL may
        bypass it or reuse a generation. Zero rows is not a full inventory.
        """
        versions = dict(versions)
        if (
            not isinstance(owner_id, str)
            or not isinstance(namespace, str)
            or any(
                not isinstance(key, str)
                or not key
                or not isinstance(value, str)
                or not value
                for key, value in versions.items()
            )
        ):
            raise ValueError("Invalid versioned scoped vector deletion")
        if not versions:
            return DeleteResult(deleted_count=0)
        sql = (
            f'DELETE FROM "{self.name}" AS record '  # noqa: S608 -- validated identifier
            "USING unnest($1::text[], $2::text[]) AS expected(id, generation) "
            "WHERE record.id = expected.id "
            "AND record.metadata -> 'owner_id' = to_jsonb($3::text) "
            "AND record.metadata -> 'collection' = to_jsonb($4::text) "
            "AND record.metadata -> '_quadkit_memory_generation' = to_jsonb(expected.generation)"
        )
        try:
            result = await self._provider.execute(
                sql, [list(versions), list(versions.values()), owner_id, namespace]
            )
        except Exception:  # noqa: BLE001 -- redact provider errors
            raise VectorError("pgvector versioned scoped delete failed") from None
        count = getattr(result, "row_count", None)
        if (
            getattr(result, "success", None) is not True
            or type(count) is not int
            or not 0 <= count <= len(versions)
        ):
            raise VectorError(
                "pgvector versioned scoped delete failed or affected an unexpected count"
            )
        return DeleteResult(deleted_count=count)

    async def add_texts(
        self,
        texts: list[str],
        embeddings: list[list[float]],
        metadatas: list[dict[str, Any]] | None = None,
        ids: list[str] | None = None,
    ) -> UpsertResult:
        records = [
            VectorRecord(
                id=ids[i] if ids else str(uuid.uuid4()),
                vector=embeddings[i],
                metadata=metadatas[i] if metadatas else {},
                content=text,
            )
            for i, text in enumerate(texts)
        ]
        return await self.upsert(records)

    async def search(self, query: SearchQuery) -> list[SearchResult]:
        import re

        if type(query.top_k) is not int or not 0 <= query.top_k <= 2**63 - 1:
            raise ValueError("pgvector top_k must be a nonnegative 64-bit integer")

        from quadkit.vector.backends.pgvector.filters import PgVectorFilterCompiler

        op = self._get_distance_operator()
        vec_str = str(query.vector)

        score_expr = f"1 - (embedding {op} $1::vector)"
        if self.distance_metric == DistanceMetric.DOT_PRODUCT:
            score_expr = f"-(embedding {op} $1::vector)"

        sql = f'SELECT id, metadata, content, {score_expr} as score FROM "{self.name}"'  # noqa: S608 -- collection name validated in BaseVectorCollection.__init__
        params: list[Any] = [vec_str]

        if query.filter:
            compiler = PgVectorFilterCompiler()
            filter_sql, filter_params = compiler.compile(query.filter)
            filter_sql_shifted = re.sub(
                r"\$(\d+)", lambda m: f"${int(m.group(1)) + 1}", filter_sql
            )
            sql = (
                f"SELECT id, metadata, content, {score_expr} as score "  # noqa: S608 -- collection name validated in BaseVectorCollection.__init__
                f'FROM "{self.name}" WHERE {filter_sql_shifted}'
            )
            params.extend(filter_params)

        params.append(query.top_k)
        sql += f" ORDER BY embedding {op} $1::vector LIMIT ${len(params)}"
        result = await self._provider.execute_query(sql, params)
        _require_success(result, "search", legacy_read=True)

        search_results: list[SearchResult] = []
        for row in result:
            metadata = row["metadata"] if query.include_metadata else {}
            search_results.append(
                SearchResult(
                    id=row["id"],
                    score=float(row["score"]),
                    metadata=metadata,
                    content=row["content"],
                )
            )

        return search_results

    async def get(self, ids: list[str]) -> list[VectorRecord]:
        sql = f'SELECT id, embedding, metadata, content FROM "{self.name}" WHERE id = ANY($1)'  # noqa: S608 -- collection name validated in BaseVectorCollection.__init__
        result = await self._provider.execute_query(sql, [ids])
        _require_success(result, "get", legacy_read=True)

        records: list[VectorRecord] = []
        for row in result:
            embedding = row["embedding"]
            vector = embedding if isinstance(embedding, list) else loads(embedding)
            records.append(
                VectorRecord(
                    id=row["id"],
                    vector=vector,
                    metadata=row["metadata"],
                    content=row["content"],
                )
            )
        return records

    async def delete(self, ids: list[str]) -> DeleteResult:
        result = await self._provider.execute_delete(self.name, "id = ANY($1)", [ids])
        _require_success(result, "delete")
        return DeleteResult(deleted_count=result.affected_rows)

    async def delete_by_filter(self, filter: MetadataFilter) -> DeleteResult:
        from quadkit.vector.backends.pgvector.filters import PgVectorFilterCompiler

        compiler = PgVectorFilterCompiler()
        filter_sql, filter_params = compiler.compile(filter)

        result = await self._provider.execute_delete(
            self.name, filter_sql, filter_params
        )
        _require_success(result, "delete by filter")
        return DeleteResult(deleted_count=result.affected_rows)

    async def count(self) -> int:
        sql = f'SELECT count(*) as count FROM "{self.name}"'  # noqa: S608 -- collection name validated in BaseVectorCollection.__init__
        result = await self._provider.execute_query(sql)
        _require_success(result, "count", legacy_read=True)
        return int(result[0]["count"])

    async def update_metadata(self, record_id: str, metadata: dict[str, Any]) -> bool:
        result = await self._provider.execute_update(
            self.name,
            {"metadata": metadata},
            "id = ?",
            [record_id],
        )
        _require_success(result, "update metadata")
        return result.affected_rows > 0

    def _get_distance_operator(self) -> str:
        if self.distance_metric == DistanceMetric.COSINE:
            return "<=>"
        if self.distance_metric == DistanceMetric.EUCLIDEAN:
            return "<->"
        if self.distance_metric == DistanceMetric.DOT_PRODUCT:
            return "<#>"
        return "<=>"
