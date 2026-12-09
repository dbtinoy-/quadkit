"""Optional-dependency, secret and wiring boundaries for quadkit-vector.

Every backend/SDK import resolves to a helpful ``quadkit-vector[<extra>]``
error when the extra is missing; the base install imports without the
optional frameworks; secrets stay ``SecretStr``-wrapped until the SDK call;
and the connect-time knob wiring (qdrant timeout/grpc, chroma ssl) is pinned.
"""

from __future__ import annotations

import subprocess
import sys
from typing import Any
from unittest.mock import MagicMock, patch

import pytest


def _poisoned(mod: str):  # type: ignore[no-untyped-def]
    """Context manager forcing ``import <mod>`` to raise ImportError."""
    return patch.dict(sys.modules, {mod: None})


class TestHelpfulExtraErrors:
    @pytest.mark.asyncio
    async def test_pinecone_missing_sdk_points_at_extra(self) -> None:
        from quadkit.vector.backends.pinecone import PineconeStore
        from quadkit.vector.config import PineconeConfig

        store = PineconeStore(PineconeConfig(api_key="k"))
        with _poisoned("pinecone"):
            with pytest.raises(ImportError, match=r"quadkit-vector\[pinecone\]"):
                await store.connect()

    @pytest.mark.asyncio
    async def test_qdrant_missing_sdk_points_at_extra(self) -> None:
        from quadkit.vector.backends.qdrant import QdrantStore
        from quadkit.vector.config import QdrantConfig

        store = QdrantStore(QdrantConfig())
        with _poisoned("qdrant_client"):
            with pytest.raises(ImportError, match=r"quadkit-vector\[qdrant\]"):
                await store.connect()

    @pytest.mark.asyncio
    async def test_chroma_missing_sdk_points_at_extra(self) -> None:
        from quadkit.vector.backends.chroma import ChromaStore
        from quadkit.vector.config import ChromaConfig

        store = ChromaStore(ChromaConfig())
        with _poisoned("chromadb"):
            with pytest.raises(ImportError, match=r"quadkit-vector\[chroma\]"):
                await store.connect()

    @pytest.mark.asyncio
    async def test_weaviate_missing_sdk_points_at_extra(self) -> None:
        from quadkit.vector.backends.weaviate.backend import WeaviateStore
        from quadkit.vector.config import WeaviateConfig

        store = WeaviateStore(WeaviateConfig())
        with _poisoned("weaviate"):
            with pytest.raises(ImportError, match=r"quadkit-vector\[weaviate\]"):
                await store.connect()

    def test_embedding_client_missing_aiohttp_points_at_extra(self) -> None:
        from quadkit.vector.embedding.client import OpenAICompatibleEmbeddingClient
        from quadkit.vector.embedding.config import EmbeddingClientConfig

        client = OpenAICompatibleEmbeddingClient(EmbeddingClientConfig())
        with _poisoned("aiohttp"):
            with pytest.raises(ImportError, match=r"quadkit-vector\[embed\]"):
                client._create_session()

    def test_cli_missing_typer_points_at_extra(self) -> None:
        from quadkit.vector.cli.commands import create_vector_app

        with _poisoned("typer"):
            with pytest.raises(ImportError, match=r"quadkit-vector\[cli\]"):
                create_vector_app()

    def test_cli_factory_works_when_typer_present(self) -> None:
        pytest.importorskip("typer")
        from quadkit.vector.cli.commands import create_vector_app

        assert create_vector_app() is not None


class TestBootWithoutOptionalFrameworks:
    def test_root_and_contributor_import_clean(self) -> None:
        code = (
            "import sys; "
            "import quadkit.vector; "
            "import quadkit.vector.cli.contributor; "
            "from quadkit.vector import cli as _cli; "
            "mods = [m for m in ('aiohttp', 'typer') if m in sys.modules]; "
            "assert not mods, mods"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert proc.returncode == 0, proc.stderr


class TestQdrantConnectWiring:
    @pytest.mark.asyncio
    async def test_connect_passes_grpc_port_and_timeout(self) -> None:
        from quadkit.vector.backends.qdrant import QdrantStore
        from quadkit.vector.config import QdrantConfig

        captured: dict[str, Any] = {}

        class FakeClient:
            def __init__(self, **kwargs: Any) -> None:
                captured.update(kwargs)

        stub = MagicMock()
        stub.AsyncQdrantClient = FakeClient
        config = QdrantConfig(
            url="http://qdrant:6333", grpc_port=6340, prefer_grpc=False, timeout=12
        )
        with patch.dict(sys.modules, {"qdrant_client": stub}):
            await QdrantStore(config).connect()
        assert captured == {
            "url": "http://qdrant:6333",
            "api_key": None,
            "grpc_port": 6340,
            "prefer_grpc": False,
            "timeout": 12,
        }

    @pytest.mark.asyncio
    async def test_memory_url_routes_to_location(self) -> None:
        from quadkit.vector.backends.qdrant import QdrantStore
        from quadkit.vector.config import QdrantConfig

        captured: dict[str, Any] = {}

        class FakeClient:
            def __init__(self, **kwargs: Any) -> None:
                captured.update(kwargs)

        stub = MagicMock()
        stub.AsyncQdrantClient = FakeClient
        with patch.dict(sys.modules, {"qdrant_client": stub}):
            await QdrantStore(QdrantConfig(url=":memory:")).connect()
        assert captured["location"] == ":memory:"
        assert "url" not in captured


class TestChromaSslWiring:
    @pytest.mark.asyncio
    async def test_use_ssl_reaches_http_client(self) -> None:
        from quadkit.vector.backends.chroma import ChromaStore
        from quadkit.vector.config import ChromaConfig

        captured: dict[str, Any] = {}
        stub = MagicMock()
        stub.Settings = MagicMock(return_value=MagicMock())

        def _http_client(**kwargs: Any) -> MagicMock:
            captured.update(kwargs)
            return MagicMock()

        stub.HttpClient = MagicMock(side_effect=_http_client)
        config = ChromaConfig(use_http_client=True, use_ssl=True)
        with patch.dict(sys.modules, {"chromadb": stub}):
            await ChromaStore(config).connect()
        assert captured["ssl"] is True

    @pytest.mark.asyncio
    async def test_ssl_defaults_off(self) -> None:
        from quadkit.vector.backends.chroma import ChromaStore
        from quadkit.vector.config import ChromaConfig

        captured: dict[str, Any] = {}
        stub = MagicMock()
        stub.Settings = MagicMock(return_value=MagicMock())

        def _http_client(**kwargs: Any) -> MagicMock:
            captured.update(kwargs)
            return MagicMock()

        stub.HttpClient = MagicMock(side_effect=_http_client)
        with patch.dict(sys.modules, {"chromadb": stub}):
            await ChromaStore(ChromaConfig(use_http_client=True)).connect()
        assert captured["ssl"] is False


class TestEmbeddingSecretsAndTls:
    def test_api_key_is_secret_str(self) -> None:
        from quadkit.vector.embedding.config import EmbeddingClientConfig

        config = EmbeddingClientConfig(api_key="sk-secret")
        assert config.api_key is not None
        assert config.api_key.get_secret_value() == "sk-secret"
        assert "sk-secret" not in repr(config)

    def test_verify_tls_defaults_on(self) -> None:
        from quadkit.vector.embedding.config import EmbeddingClientConfig

        assert EmbeddingClientConfig().verify_tls is True

    @pytest.mark.asyncio
    async def test_bearer_header_uses_secret_value(self) -> None:
        pytest.importorskip("aiohttp")
        from quadkit.vector.embedding.client import OpenAICompatibleEmbeddingClient
        from quadkit.vector.embedding.config import EmbeddingClientConfig

        client = OpenAICompatibleEmbeddingClient(
            EmbeddingClientConfig(api_key="sk-secret")
        )
        session = client._create_session()
        try:
            assert session.headers["Authorization"] == "Bearer sk-secret"
        finally:
            await session.close()

    @pytest.mark.asyncio
    async def test_verify_tls_off_disables_connector_verification(self) -> None:
        pytest.importorskip("aiohttp")
        from quadkit.vector.embedding.client import OpenAICompatibleEmbeddingClient
        from quadkit.vector.embedding.config import EmbeddingClientConfig

        client = OpenAICompatibleEmbeddingClient(
            EmbeddingClientConfig(verify_tls=False)
        )
        session = client._create_session()
        try:
            assert session.connector is not None
            assert session.connector._ssl is False
        finally:
            await session.close()

    @pytest.mark.asyncio
    async def test_verify_tls_on_keeps_verification(self) -> None:
        pytest.importorskip("aiohttp")
        from quadkit.vector.embedding.client import OpenAICompatibleEmbeddingClient
        from quadkit.vector.embedding.config import EmbeddingClientConfig

        client = OpenAICompatibleEmbeddingClient(EmbeddingClientConfig())
        session = client._create_session()
        try:
            assert session.connector is not None
            assert session.connector._ssl is not False
        finally:
            await session.close()
