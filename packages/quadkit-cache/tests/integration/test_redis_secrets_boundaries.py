"""Real Redis checks for encrypted secret storage and literal scanning."""

import os
from uuid import uuid4

import pytest

from quadkit.cache.stores.redis_secrets import RedisSecretStore

Fernet = pytest.importorskip("cryptography.fernet").Fernet


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("decode_responses", [True, False])
@pytest.mark.skipif(
    not os.environ.get("QUADKIT_TEST_REDIS_URL"), reason="live Redis required"
)
async def test_encrypted_roundtrip_and_literal_prefix(decode_responses):
    import redis.asyncio as redis

    client = redis.from_url(
        os.environ["QUADKIT_TEST_REDIS_URL"], decode_responses=decode_responses
    )
    root = "qk-" + uuid4().hex
    namespace = root + "[*]\\:"
    foreign = "secret:" + root + "*:foreign"
    key = Fernet.generate_key()
    store = RedisSecretStore(client=client, prefix=namespace, encryption_key=key)
    names = ["api*one", "api?two", "other"]
    try:
        await client.set(foreign, "foreign-secret")
        for name in names:
            await store.set_secret(name, "private-value")
        assert await store.get_secret(names[0]) == "private-value"
        raw = await client.get("secret:" + namespace + names[0])
        assert raw not in ("private-value", b"private-value")
        assert await store.list_secrets("api*") == ["api*one"]
        assert await store.list_secrets() == sorted(names)
        with pytest.raises(RuntimeError, match="decryption failed"):
            await RedisSecretStore(
                client=client, prefix=namespace, encryption_key=Fernet.generate_key()
            ).get_secret(names[0])
        await store.delete_secret(names[0])
        assert await store.get_secret(names[0]) is None

        class LostReply:
            async def set(self, *args, **kwargs):
                await client.set(*args, **kwargs)

        with pytest.raises(RuntimeError, match="outcome unknown"):
            await RedisSecretStore(
                client=LostReply(), prefix=namespace, encryption_key=key
            ).set_secret(names[0], "new-value")
        assert await store.get_secret(names[0]) == "new-value"
    finally:
        await client.delete(foreign, *["secret:" + namespace + name for name in names])
        await client.aclose()
