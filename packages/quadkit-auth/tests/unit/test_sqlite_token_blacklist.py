"""The explicit SQLite JWT blacklist persists and claims across processes."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading

from pydantic import SecretStr
import pytest

from quadkit.auth.authn.core import User
from quadkit.auth.authn.jwt import JWTTokenManager
from quadkit.auth.storage import SQLiteTokenBlacklist
from quadkit.contracts.auth.token import AtomicTokenClaimProtocol
from quadkit.primitives import clock as ambient_clock


def manager(store):
    return JWTTokenManager(
        current_key_id="default",
        keys={"default": SecretStr("secret_key_at_least_32_bytes_long_for_tests")},
        cache_service=store,
    )


def user():
    return User(
        user_id="private-user-1", name="private name", email="private@example.test"
    )


async def test_creation_refusal_and_storage_revalidation(tmp_path):
    path = tmp_path / "revocation.db"
    store = await SQLiteTokenBlacklist.create_new(path)
    assert path.stat().st_mode & 0o777 == 0o600
    assert isinstance(store, AtomicTokenClaimProtocol)
    original = path.read_bytes()
    with pytest.raises(FileExistsError):
        await SQLiteTokenBlacklist.create_new(path)
    assert path.read_bytes() == original
    with pytest.raises(ValueError, match="absolute"):
        SQLiteTokenBlacklist(Path("relative.db"))
    missing = tmp_path / "missing.db"
    with pytest.raises(sqlite3.OperationalError):
        await SQLiteTokenBlacklist.open_existing(missing)
    assert not missing.exists()
    invalid = tmp_path / "invalid.db"
    with sqlite3.connect(invalid) as db:
        db.execute("CREATE TABLE other (value TEXT)")
    before = invalid.read_bytes()
    with pytest.raises(ValueError, match="Incompatible"):
        await SQLiteTokenBlacklist.open_existing(invalid)
    assert invalid.read_bytes() == before
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE unexpected (value TEXT)")
    with pytest.raises(ValueError, match="Incompatible"):
        await store.exists("jwt:blacklist:" + "a" * 64)
    with pytest.raises(ValueError, match="Incompatible"):
        await store.set("jwt:blacklist:" + "a" * 64, "1", 20)
    path.unlink()
    with pytest.raises(sqlite3.OperationalError):
        await store.exists("jwt:blacklist:" + "a" * 64)
    assert not path.exists()


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
async def test_creation_refuses_existing_sidecars(tmp_path, suffix):
    path = tmp_path / "revocation.db"
    sidecar = Path(str(path) + suffix)
    sidecar.write_bytes(b"preserve")
    with pytest.raises(FileExistsError):
        await SQLiteTokenBlacklist.create_new(path)
    assert sidecar.read_bytes() == b"preserve"
    assert not path.exists()


async def test_real_jwt_logout_survives_new_manager_and_hides_secrets(tmp_path):
    path = tmp_path / "revocation.db"
    store = await SQLiteTokenBlacklist.create_new(path)
    first = manager(store)
    token = first.create_access_token(user())
    second_token = first.create_access_token(user())
    assert (await first.verify_token(token)).is_ok()
    assert (await first.logout(token)).is_ok()
    second = manager(await SQLiteTokenBlacklist.open_existing(path))
    assert (await second.verify_token(token)).is_err()
    assert (await second.verify_token(second_token)).is_ok()
    assert (await second.logout_all_user_tokens(user().user_id)).is_ok()
    third = manager(await SQLiteTokenBlacklist.open_existing(path))
    assert (await third.verify_token(second_token)).is_err()
    raw = path.read_bytes()
    for secret in (token, user().user_id, user().email):
        assert secret.encode() not in raw
    with sqlite3.connect(path) as db:
        assert all(
            len(row[0]) == 64
            for row in db.execute("SELECT key_hash FROM jwt_blacklist_entries")
        )


async def test_expiry_never_shortens_and_claims_cannot_be_reused(tmp_path, monkeypatch):
    store = await SQLiteTokenBlacklist.create_new(tmp_path / "revocation.db")
    time = [1000.0]
    monkeypatch.setattr(ambient_clock, "timestamp", lambda: time[0])
    key = "jwt:blacklist:" + "a" * 64
    await store.set(key, "1", 100)
    await store.set(key, "1", 10)
    time[0] = 1050.0
    assert await store.exists(key)
    assert not await store.claim_token_once(key, 100)
    time[0] = 1101.0
    assert not await store.exists(key)
    # Expired refresh hashes remain tombstones; deletion is not automatic.
    assert not await store.claim_token_once(key, 100)
    fresh = "jwt:blacklist:" + "b" * 64
    assert await store.claim_token_once(fresh, 1)
    assert await store.exists(fresh)
    time[0] += 1
    assert not await store.exists(fresh)


@pytest.mark.parametrize("ttl", [None, True, 0, -1, float("nan"), float("inf")])
async def test_invalid_ttl_fails_before_writing(tmp_path, ttl):
    path = tmp_path / "revocation.db"
    store = await SQLiteTokenBlacklist.create_new(path)
    before = path.read_bytes()
    with pytest.raises(ValueError, match="TTL"):
        await store.set("jwt:blacklist:" + "a" * 64, "1", ttl)
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "key",
    [
        "",
        "arbitrary",
        "jwt:blacklist:ABC",
        "jwt:blacklist:user:",
        "jwt:blacklist:user:bad\nsubject",
        "jwt:blacklist:user:" + "x" * 256,
    ],
)
async def test_invalid_keys_refused(tmp_path, key):
    store = await SQLiteTokenBlacklist.create_new(tmp_path / "revocation.db")
    with pytest.raises(ValueError, match="key"):
        await store.exists(key)
    with pytest.raises(ValueError, match="key"):
        await store.set(key, "1", 20)
    with pytest.raises(ValueError, match="key"):
        await store.claim_token_once(key, 20)


async def test_claim_expiring_while_waiting_does_not_win(tmp_path, monkeypatch):
    store = await SQLiteTokenBlacklist.create_new(tmp_path / "revocation.db")
    current = [1000.0]
    monkeypatch.setattr(ambient_clock, "timestamp", lambda: current[0])
    started, proceed = threading.Event(), threading.Event()
    write = store._write

    def delayed(*args):
        started.set()
        if not proceed.wait(5):
            raise RuntimeError("test timed out")
        return write(*args)

    monkeypatch.setattr(store, "_write", delayed)
    key = "jwt:blacklist:" + "c" * 64
    task = asyncio.create_task(store.claim_token_once(key, 1))
    assert await asyncio.to_thread(started.wait, 5)
    current[0] = 1002.0
    proceed.set()
    assert await task is False
    assert not await store.exists(key)


async def test_invalid_clock_fails_closed(tmp_path, monkeypatch):
    store = await SQLiteTokenBlacklist.create_new(tmp_path / "revocation.db")
    mgr = manager(store)
    token = mgr.create_access_token(user())
    monkeypatch.setattr(ambient_clock, "timestamp", lambda: float("nan"))
    assert (await mgr.verify_token(token)).is_err()
    with pytest.raises(RuntimeError, match="clock"):
        await store.exists("jwt:blacklist:" + "a" * 64)
    with pytest.raises(RuntimeError, match="clock"):
        await store.set("jwt:blacklist:" + "a" * 64, "1", 10)


async def test_missing_blacklist_fails_closed_during_jwt_verification(tmp_path):
    path = tmp_path / "revocation.db"
    store = await SQLiteTokenBlacklist.create_new(path)
    mgr = manager(store)
    token = mgr.create_access_token(user())
    assert (await mgr.logout(token)).is_ok()
    path.unlink()
    assert (await mgr.verify_token(token)).is_err()
    with pytest.raises(sqlite3.OperationalError):
        await mgr.logout(token)
    assert not path.exists()


async def test_corrupted_row_fails_closed_on_verified_token(tmp_path):
    path = tmp_path / "revocation.db"
    store = await SQLiteTokenBlacklist.create_new(path)
    mgr = manager(store)
    token = mgr.create_access_token(user())
    await mgr.logout(token)
    with sqlite3.connect(path) as db:
        db.execute("UPDATE jwt_blacklist_entries SET expires_at = 'corrupt'")
    assert (await mgr.verify_token(token)).is_err()
    with pytest.raises(ValueError, match="Invalid JWT blacklist entry"):
        await mgr.logout(token)


def test_real_refresh_rotation_has_one_winner_across_processes(tmp_path):
    path = tmp_path / "revocation.db"
    store = asyncio.run(SQLiteTokenBlacklist.create_new(path))
    original = manager(store).create_refresh_token(user())
    script = """\
import asyncio, sys
from pathlib import Path
from pydantic import SecretStr
from quadkit.auth.authn.jwt import JWTTokenManager
from quadkit.auth.storage import SQLiteTokenBlacklist
async def go():
    store = await SQLiteTokenBlacklist.open_existing(Path(sys.argv[1]))
    mgr = JWTTokenManager(current_key_id='default', keys={'default': SecretStr('secret_key_at_least_32_bytes_long_for_tests')}, cache_service=store)
    result = await mgr.refresh_with_rotation(sys.stdin.read())
    print('CLAIM_WIN' if result.is_ok() else 'CLAIM_DENIED')
asyncio.run(go())
"""
    barrier = threading.Barrier(4, timeout=10)

    def run(_):
        barrier.wait()
        return subprocess.run(
            [sys.executable, "-c", script, str(path)],
            input=original,
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
        )

    with ThreadPoolExecutor(max_workers=4) as executor:
        runs = list(executor.map(run, range(4)))
    assert all(run.returncode == 0 for run in runs), [
        (run.stdout, run.stderr) for run in runs
    ]
    assert sum("CLAIM_WIN" in run.stdout for run in runs) == 1
    assert sum("CLAIM_DENIED" in run.stdout for run in runs) == 3
    # No raw refresh token, user id, or email is persisted.
    data = path.read_bytes()
    assert original.encode() not in data
    assert user().user_id.encode() not in data
    assert user().email.encode() not in data


async def test_auth_module_uses_explicit_sqlite_backend_after_restart(tmp_path):
    from quadkit.app import Application
    from quadkit.auth.authn.services import AuthenticationService
    from quadkit.auth.config import AuthConfig, JWTConfig
    from quadkit.auth.module import AuthModule

    path = tmp_path / "blacklist.db"
    key = "host-composition-test-secret-at-least-32-characters"
    config = AuthConfig(secret_key=key, token=JWTConfig(secret_key=key))

    async def boot(store):
        app = Application()
        app.add_modules([AuthModule.configure(config, cache_service=store)])
        await app.start()
        return app

    app = await boot(await SQLiteTokenBlacklist.create_new(path))
    try:
        auth = await app.container.resolve(AuthenticationService)
        token = auth.token_manager.create_access_token(user())
        assert (await auth.token_manager.verify_token(token)).is_ok()
        assert (await auth.token_manager.logout(token)).is_ok()
    finally:
        await app.stop()
    app = await boot(await SQLiteTokenBlacklist.open_existing(path))
    try:
        auth = await app.container.resolve(AuthenticationService)
        assert (await auth.token_manager.verify_token(token)).is_err()
    finally:
        await app.stop()


def test_interrupted_sqlite_transaction_recovers_without_partial_claim(tmp_path):
    import select

    path = tmp_path / "revocation.db"
    store = asyncio.run(SQLiteTokenBlacklist.create_new(path))
    committed = "jwt:blacklist:" + "a" * 64
    asyncio.run(store.set(committed, "1", 1000))
    script = """\
import hashlib, sqlite3, sys
conn = sqlite3.connect(sys.argv[1], isolation_level=None)
conn.execute('BEGIN IMMEDIATE')
key = 'jwt:blacklist:' + 'b' * 64
conn.execute('INSERT INTO jwt_blacklist_entries VALUES (?, ?)', (hashlib.sha256(key.encode()).hexdigest(), 9999999999))
print('READY', flush=True)
sys.stdin.read()
"""
    process = subprocess.Popen(
        [sys.executable, "-c", script, str(path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )  # noqa: S603
    try:
        assert process.stdout is not None
        ready, _, _ = select.select([process.stdout], [], [], 10)
        assert ready, "child did not acquire the transaction"
        assert process.stdout.readline().strip() == "READY"
        process.kill()
        process.wait(timeout=10)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                stream.close()
    reopened = asyncio.run(SQLiteTokenBlacklist.open_existing(path))
    assert asyncio.run(reopened.exists(committed))
    assert not asyncio.run(reopened.exists("jwt:blacklist:" + "b" * 64))
