"""Fail-closed encryption, Redis response and privacy checks."""

import builtins
from unittest.mock import AsyncMock

import pytest

from quadkit.cache.stores.redis_secrets import RedisSecretStore

Fernet = pytest.importorskip("cryptography.fernet").Fernet


def test_missing_cryptography_cannot_silently_write_plaintext(monkeypatch):
    original = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "cryptography.fernet":
            raise ImportError("not installed")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(ImportError, match="cryptography is required"):
        RedisSecretStore(encryption_key=Fernet.generate_key())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "value", [b"plaintext-private", Fernet(Fernet.generate_key()).encrypt(b"private")]
)
async def test_wrong_key_or_plaintext_fails_closed(value):
    client = type("Client", (), {})()
    client.get = AsyncMock(return_value=value)
    with pytest.raises(RuntimeError, match="Secret decryption failed") as caught:
        await RedisSecretStore(
            client=client, encryption_key=Fernet.generate_key()
        ).get_secret("key")
    assert "private" not in str(caught.value)
    assert caught.value.__cause__ is None


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [None, False, 1, "OK", b"OK"])
async def test_invalid_write_ack_is_unknown(bad):
    client = type("Client", (), {})()
    client.set = AsyncMock(return_value=bad)
    with pytest.raises(RuntimeError, match="outcome unknown"):
        await RedisSecretStore(client=client).set_secret("key", "value")


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [None, True, False, 2, "1"])
async def test_invalid_delete_ack_is_unknown(bad):
    client = type("Client", (), {})()
    client.delete = AsyncMock(return_value=bad)
    with pytest.raises(RuntimeError, match="outcome unknown"):
        await RedisSecretStore(client=client).delete_secret("key")


@pytest.mark.asyncio
async def test_health_redacts_url_and_exception():
    client = type("Client", (), {})()
    client.ping = AsyncMock(side_effect=ConnectionError("private exception"))
    result = await RedisSecretStore(
        url="redis://user:private@host", client=client
    ).health_check()
    assert "private" not in repr(result)
    assert "redis://" not in repr(result)
