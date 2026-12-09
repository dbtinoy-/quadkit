"""PostgreSQL pgvector implementation using the framework's DatabaseProviderProtocol."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from quadkit.contracts.data.identifiers import validate_identifier
from quadkit.contracts.data.vector import (
    CollectionConfig,
    CollectionInfo,
    DistanceMetric,
    IndexState,
    IndexType,
    UpsertResult,
)
from quadkit.vector.backends.base import BaseVectorStore
from quadkit.vector.backends.pgvector.collection import (
    PgVectorCollection,
    _require_success,
)
from quadkit.vector.config import PgVectorConfig

if TYPE_CHECKING:
    from quadkit.contracts.core.health import HealthCheckResult
    from quadkit.contracts.data import DatabaseProviderProtocol


class PgVectorStore(BaseVectorStore):
    """PostgreSQL vector store using pgvector extension."""

    def __init__(
        self, provider: DatabaseProviderProtocol, config: PgVectorConfig | None = None
    ):
        self._provider = provider
        self._config = config or PgVectorConfig()

    async def connect(self) -> None:
        await self._provider.connect()
        if self._config.create_extension:
            result = await self._provider.execute(
                "CREATE EXTENSION IF NOT EXISTS vector"
            )
            _require_success(result, "extension creation")

    async def disconnect(self) -> None:
        await self._provider.disconnect()

    async def health_check(self, timeout: float = 5.0) -> HealthCheckResult:
        return await self._provider.health_check(timeout=timeout)

    async def list_collections(self) -> list[CollectionInfo]:
        sql = """
            SELECT table_name, column_name, data_type, udt_name
            FROM information_schema.columns
            WHERE udt_name = 'vector'
        """
        result = await self._provider.execute_query(sql)
        _require_success(result, "list collections", legacy_read=True)

        collections = []
        for row in result:
            table_name = row["table_name"]
            collections.append(
                CollectionInfo(
                    name=table_name,
                    dimension=0,
                    distance_metric=DistanceMetric.COSINE,
                    index_type=IndexType.HNSW,
                    vector_count=0,
                    state=IndexState.READY,
                )
            )
        return collections

    async def create_collection(self, config: CollectionConfig) -> None:
        table_name = validate_identifier(config.name)
        index_name = validate_identifier(f"idx_{table_name}_embedding")
        metadata_index_name = validate_identifier(f"idx_{table_name}_metadata")
        dim = config.dimension
        if type(dim) is not int or dim <= 0:
            raise ValueError("pgvector dimension must be a positive integer")
        if config.index_type == IndexType.HNSW and (
            type(config.hnsw_m) is not int
            or config.hnsw_m <= 0
            or type(config.hnsw_ef_construction) is not int
            or config.hnsw_ef_construction <= 0
        ):
            raise ValueError("pgvector HNSW parameters must be positive integers")

        sql = f"""
            CREATE TABLE IF NOT EXISTS "{table_name}" (
                id TEXT PRIMARY KEY,
                embedding vector({dim}),
                metadata JSONB,
                content TEXT
            )
        """
        result = await self._provider.execute(sql)
        _require_success(result, "table creation")

        ops = self._get_operator_class(config.distance_metric)
        index_type = "hnsw" if config.index_type == IndexType.HNSW else "ivfflat"
        if index_type == "hnsw":
            # HNSW with configurable m and ef_construction
            m = config.hnsw_m or 16
            ef_construction = config.hnsw_ef_construction or 64
            index_sql = f"""
                CREATE INDEX IF NOT EXISTS "{index_name}" ON "{table_name}" 
                USING hnsw (embedding {ops})
                WITH (m = {m}, ef_construction = {ef_construction})
            """
        else:
            # IVFFlat with configured lists
            index_sql = f"""
                CREATE INDEX IF NOT EXISTS "{index_name}" ON "{table_name}"
                USING ivfflat (embedding {ops}) WITH (lists = {self._config.default_lists})
            """

        result = await self._provider.execute(index_sql)
        _require_success(result, "vector index creation")

        # Add metadata GIN index for faster JSONB filtering
        result = await self._provider.execute(
            f'CREATE INDEX IF NOT EXISTS "{metadata_index_name}" ON "{table_name}" USING gin (metadata)'
        )
        _require_success(result, "metadata index creation")

    async def delete_collection(self, name: str) -> None:
        safe_name = validate_identifier(name)
        result = await self._provider.execute(f'DROP TABLE IF EXISTS "{safe_name}"')
        _require_success(result, "collection deletion")

    async def collection_exists(self, name: str) -> bool:
        return await self._provider.table_exists(name)

    async def get_collection(self, name: str) -> PgVectorCollection:
        return PgVectorCollection(self._provider, name, 0, DistanceMetric.COSINE)

    def _get_operator_class(self, metric: DistanceMetric) -> str:
        if metric == DistanceMetric.COSINE:
            return "vector_cosine_ops"
        if metric == DistanceMetric.EUCLIDEAN:
            return "vector_l2_ops"
        if metric == DistanceMetric.DOT_PRODUCT:
            return "vector_ip_ops"
        return "vector_cosine_ops"

    async def add_texts(
        self,
        texts: list[str],
        embeddings: list[list[float]] | None = None,
        metadatas: list[dict[str, Any]] | None = None,
        collection_name: str | None = None,
    ) -> UpsertResult:
        name = collection_name or "default"
        if not await self.collection_exists(name):
            raise RuntimeError(f"Collection {name} does not exist")
        if embeddings is None:
            raise ValueError("embeddings must be provided")
        col = await self.get_collection(name)
        return await col.add_texts(texts, embeddings, metadatas)
