"""Opt-in local Redis process proof; does not claim crash-safe delivery."""

from __future__ import annotations

import json  # noqa: TID251 - reading the subprocess probe output
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
import uuid

import pytest

redis = pytest.importorskip("redis")
SERVER = os.environ.get("QK_TEST_REDIS_SERVER")
pytestmark = pytest.mark.skipif(
    not SERVER,
    reason="set QK_TEST_REDIS_SERVER to an isolated local redis-server binary",
)

CHILD = r"""
import asyncio, json, os, signal, sys
from pathlib import Path
from quadkit.tasks.backends.redis import RedisTaskQueue
from quadkit.tasks.dlq.core import DeadLetterQueue
from quadkit.tasks.execution.worker import TaskWorker, TaskWorkerServices
from quadkit.tasks.models.job import JobProtocol

mode, url, name, job_id, output = sys.argv[1:]

async def main():
    class Queue(RedisTaskQueue):
        def __init__(self):
            super().__init__(url, name)
            self.settled = asyncio.Event()
        async def ack(self, task_id):
            await super().ack(task_id)
            self.settled.set()
        async def nack(self, task_id, requeue=True):
            await super().nack(task_id, requeue)
            self.settled.set()
    queue = Queue()
    if mode == "produce":
        result = await queue.enqueue(JobProtocol(id=job_id, name="probe", kwargs={"value": job_id}))
        assert result.is_ok() and result.unwrap() == job_id
    elif mode == "crash":
        job = await queue.dequeue()
        assert job is not None and job.id == job_id
        os._exit(23)
    else:
        called = []
        entered = asyncio.Event()
        async def handler(value):
            called.append(value)
            entered.set()
            if mode == "handler-crash":
                os.kill(os.getpid(), signal.SIGKILL)
            if mode == "failure":
                raise ValueError("sensitive test detail")
            if mode == "cancel":
                await asyncio.Event().wait()
        dlq = DeadLetterQueue()
        worker = TaskWorker("external", queue, {"probe": handler}, services=TaskWorkerServices(dead_letter_queue=dlq))
        await worker.start()
        try:
            if mode == "cancel":
                await asyncio.wait_for(entered.wait(), timeout=12)
                await worker.stop()
            await asyncio.wait_for(queue.settled.wait(), timeout=12)
            Path(output).write_text(json.dumps({"calls": called, "failures": len(dlq.list_failed())}))
        finally:
            if worker.running:
                await worker.stop(drain=True)
    await queue.close()

asyncio.run(main())
"""


@pytest.fixture
def local_redis(tmp_path: Path):
    """Start and terminate a private disposable Redis server on loopback."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    proc = subprocess.Popen(
        [
            SERVER,
            "--bind",
            "127.0.0.1",
            "--port",
            str(port),
            "--save",
            "",
            "--appendonly",
            "no",
            "--dir",
            str(tmp_path),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    client = redis.Redis(host="127.0.0.1", port=port, socket_connect_timeout=0.2)
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError("Private Redis server exited before startup")
            try:
                if client.ping():
                    break
            except redis.ConnectionError:
                time.sleep(0.05)
        else:
            raise RuntimeError("Private Redis server did not start")
        yield f"redis://127.0.0.1:{port}/0", client
    finally:
        client.close()
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def _child(
    mode: str, url: str, name: str, job_id: str, output: Path
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", CHILD, mode, url, name, job_id, str(output)],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def test_separate_processes_settle_success_and_terminal_failure(
    local_redis, tmp_path: Path
) -> None:
    """Producers and restarted worker processes share and settle Redis jobs."""
    url, client = local_redis
    name = "qk-test-" + uuid.uuid4().hex
    for mode, job_id, failures in (("success", "first", 0), ("failure", "second", 1)):
        producer = _child("produce", url, name, job_id, tmp_path / "unused")
        assert producer.returncode == 0, producer.stderr
        assert client.zcard(name) == 1
        output = tmp_path / f"{job_id}.json"
        worker = _child(mode, url, name, job_id, output)
        assert worker.returncode == 0, worker.stderr
        assert json.loads(output.read_text()) == {
            "calls": [job_id],
            "failures": failures,
        }
        assert client.zcard(name) == 0
        assert client.hlen(name + ":tasks") == 0
        assert client.hlen(name + ":processing") == 0


def test_crashed_redis_consumer_leaves_processing_record(
    local_redis, tmp_path: Path
) -> None:
    """Document the current lack of automatic recovery after a hard crash."""
    url, client = local_redis
    name = "qk-test-" + uuid.uuid4().hex
    assert _child("produce", url, name, "stranded", tmp_path / "unused").returncode == 0
    worker = _child("crash", url, name, "stranded", tmp_path / "unused")
    assert worker.returncode == 23, worker.stderr
    assert client.zcard(name) == 0
    assert client.hexists(name + ":processing", "stranded")


def test_graceful_stop_requeues_for_another_process(
    local_redis, tmp_path: Path
) -> None:
    """A cancelled running handler can be picked up by a new worker."""
    url, client = local_redis
    name = "qk-test-" + uuid.uuid4().hex
    assert _child("produce", url, name, "retry", tmp_path / "unused").returncode == 0
    stopped = _child("cancel", url, name, "retry", tmp_path / "stopped.json")
    assert stopped.returncode == 0, stopped.stderr
    assert client.zcard(name) == 1
    assert client.hlen(name + ":processing") == 0
    worker = _child("success", url, name, "retry", tmp_path / "completed.json")
    assert worker.returncode == 0, worker.stderr
    assert json.loads((tmp_path / "completed.json").read_text())["calls"] == ["retry"]
    assert client.zcard(name) == 0
    assert client.hlen(name + ":processing") == 0


LEASED_CHILD = CHILD.replace(
    "from quadkit.tasks.backends.redis import RedisTaskQueue",
    "from quadkit.tasks.backends.redis_leased import RedisLeasedTaskQueue as RedisTaskQueue",
).replace(
    "super().__init__(url, name)", "super().__init__(url, name, lease_seconds=0.25)"
)


def _leased_child(
    mode: str, url: str, name: str, job_id: str, output: Path
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", LEASED_CHILD, mode, url, name, job_id, str(output)],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def test_leased_queue_recovers_a_hard_crashed_worker(
    local_redis, tmp_path: Path
) -> None:
    """A new worker recovers the expired lease of a dead consumer."""
    url, client = local_redis
    name = "qk-test-" + uuid.uuid4().hex
    prefix = f"qk:tasks:leased:{{{name}}}"
    producer = _leased_child("produce", url, name, "crashed", tmp_path / "unused")
    assert producer.returncode == 0, producer.stderr
    crashed = _leased_child("handler-crash", url, name, "crashed", tmp_path / "unused")
    assert crashed.returncode == -9, crashed.stderr
    assert client.zcard(prefix + ":leases") == 1
    replacement = _leased_child(
        "success", url, name, "crashed", tmp_path / "result.json"
    )
    assert replacement.returncode == 0, replacement.stderr
    assert json.loads((tmp_path / "result.json").read_text()) == {
        "calls": ["crashed"],
        "failures": 0,
    }
    assert client.zcard(prefix + ":leases") == 0
    assert client.zcard(prefix + ":ready") == 0
    assert client.hlen(prefix + ":payloads") == 0


def test_leased_queue_fences_stale_ack_and_nack(local_redis) -> None:
    """An expired owner cannot delete or requeue another owner's delivery."""
    import asyncio

    from quadkit.tasks.backends.redis_leased import RedisLeasedTaskQueue
    from quadkit.tasks.exceptions import TaskError
    from quadkit.tasks.models.job import JobProtocol

    url, _client = local_redis
    name = "qk-test-" + uuid.uuid4().hex

    async def scenario() -> None:
        first = RedisLeasedTaskQueue(url, name, lease_seconds=0.1)
        second = RedisLeasedTaskQueue(url, name, lease_seconds=5)
        try:
            assert (await first.enqueue(JobProtocol(id="one", name="probe"))).is_ok()
            assert (await first.dequeue()).id == "one"
            await asyncio.sleep(0.2)
            assert (
                await first.dequeue() is None
            )  # The same instance cannot replace its outstanding token.
            assert (await second.dequeue()).id == "one"
            with pytest.raises(TaskError, match="no longer owned"):
                await first.ack("one")
            assert (await second.get_job("one")).id == "one"
            await second.nack("one", requeue=True)
            assert (await second.dequeue()).id == "one"
            await second.ack("one")
            assert await second.get_job("one") is None
        finally:
            await first.close()
            await second.close()

    asyncio.run(scenario())


def test_leased_queue_priority_delay_duplicates_and_clear(local_redis) -> None:
    """Exercise queue ordering, uniqueness and destructive administrative operations."""
    import asyncio

    from quadkit.tasks.backends.redis_leased import RedisLeasedTaskQueue
    from quadkit.tasks.exceptions import TaskError
    from quadkit.tasks.models.job import JobProtocol

    url, _client = local_redis
    name = "qk-test-" + uuid.uuid4().hex

    async def scenario() -> None:
        queue = RedisLeasedTaskQueue(url, name, lease_seconds=5)
        try:
            for job in (
                JobProtocol(id="low", name="probe", priority=1),
                JobProtocol(id="high", name="probe", priority=5),
                JobProtocol(
                    id="delayed", name="probe", priority=9, scheduled_at=time.time() + 1
                ),
            ):
                assert (await queue.enqueue(job)).is_ok()
            assert (await queue.enqueue(JobProtocol(id="high", name="other"))).is_err()
            assert await queue.get_task_count() == 3
            assert (await queue.dequeue()).id == "high"
            await queue.ack("high")
            assert (await queue.dequeue()).id == "low"
            await queue.nack("low", requeue=False)
            assert await queue.dequeue() is None
            await asyncio.sleep(1.1)
            assert (await queue.dequeue()).id == "delayed"
            await queue.clear()
            assert (await queue.enqueue(JobProtocol(id="delayed", name="new"))).is_ok()
            with pytest.raises(TaskError, match="no longer owned"):
                await queue.ack("delayed")
            assert (await queue.dequeue()).name == "new"
            assert await queue.delete_job("delayed")
            with pytest.raises(TaskError, match="no longer owned"):
                await queue.ack("delayed")
            assert not await queue.delete_job("missing")
            assert await queue.get_task_count() == 0
        finally:
            await queue.close()

    asyncio.run(scenario())


def test_leased_queue_shared_instance_and_late_owner(local_redis) -> None:
    """Shared consumers get unique jobs and expired owners cannot settle."""
    import asyncio

    from quadkit.tasks.backends.redis_leased import RedisLeasedTaskQueue
    from quadkit.tasks.exceptions import TaskError
    from quadkit.tasks.models.job import JobProtocol

    url, _client = local_redis
    name = "qk-test-" + uuid.uuid4().hex

    async def scenario() -> None:
        shared = RedisLeasedTaskQueue(url, name, lease_seconds=0.15)
        other = RedisLeasedTaskQueue(url, name, lease_seconds=5)
        try:
            for i in range(25):
                assert (
                    await shared.enqueue(JobProtocol(id=str(i), name="probe"))
                ).is_ok()
            jobs = await asyncio.gather(*(shared.dequeue() for _ in range(25)))
            assert len({job.id for job in jobs if job is not None}) == 25
            await asyncio.gather(
                *(shared.ack(job.id) for job in jobs if job is not None)
            )
            assert (await shared.enqueue(JobProtocol(id="late", name="probe"))).is_ok()
            assert (await shared.dequeue()).id == "late"
            await asyncio.sleep(0.25)
            # Expired ownership is invalid even before a replacement claims it.
            with pytest.raises(TaskError, match="no longer owned"):
                await shared.ack("late")
            assert (await other.dequeue()).id == "late"
            await other.ack("late")
        finally:
            await shared.close()
            await other.close()

    asyncio.run(scenario())


def test_leased_queue_recovers_claim_with_lost_response(local_redis) -> None:
    """A committed claim whose response is lost becomes available after expiry."""
    import asyncio

    from quadkit.tasks.backends.redis_leased import RedisLeasedTaskQueue
    from quadkit.tasks.models.job import JobProtocol

    url, _client = local_redis
    name = "qk-test-" + uuid.uuid4().hex

    async def scenario() -> None:
        first = RedisLeasedTaskQueue(url, name, lease_seconds=0.1)
        second = RedisLeasedTaskQueue(url, name, lease_seconds=5)
        original = first._eval

        async def lost_response(script, *args):
            await original(script, *args)
            raise asyncio.CancelledError

        try:
            assert (await first.enqueue(JobProtocol(id="lost", name="probe"))).is_ok()
            first._eval = lost_response
            with pytest.raises(asyncio.CancelledError):
                await first.dequeue()
            assert await second.dequeue() is None
            await asyncio.sleep(0.2)
            assert (await second.dequeue()).id == "lost"
            await second.ack("lost")
        finally:
            await first.close()
            await second.close()

    asyncio.run(scenario())


def test_leased_queue_lost_settlement_response_allows_reused_id(local_redis) -> None:
    """An ambiguous completed ack cannot leave a permanent local ID reservation."""
    import asyncio

    from quadkit.tasks.backends.redis_leased import RedisLeasedTaskQueue
    from quadkit.tasks.models.job import JobProtocol

    url, _client = local_redis
    name = "qk-test-" + uuid.uuid4().hex

    async def scenario() -> None:
        queue = RedisLeasedTaskQueue(url, name, lease_seconds=5)
        original = queue._eval
        try:
            assert (await queue.enqueue(JobProtocol(id="same", name="first"))).is_ok()
            assert (await queue.dequeue()).name == "first"

            async def lost_response(script, *args):
                await original(script, *args)
                raise ConnectionError("response lost")

            queue._eval = lost_response
            with pytest.raises(ConnectionError):
                await queue.ack("same")
            queue._eval = original
            assert (await queue.enqueue(JobProtocol(id="same", name="second"))).is_ok()
            assert (await queue.dequeue()).name == "second"
            await queue.ack("same")
        finally:
            await queue.close()

    asyncio.run(scenario())


def test_leased_queue_sequence_exhaustion_preserves_state(local_redis) -> None:
    """Sequence exhaustion refuses the transition before changing queue data."""
    import asyncio

    from quadkit.tasks.backends.redis_leased import RedisLeasedTaskQueue
    from quadkit.tasks.models.job import JobProtocol

    url, client = local_redis
    name = "qk-test-" + uuid.uuid4().hex
    seq = f"qk:tasks:leased:{{{name}}}:seq"

    async def scenario() -> None:
        queue = RedisLeasedTaskQueue(url, name, lease_seconds=5)
        try:
            assert (await queue.enqueue(JobProtocol(id="one", name="probe"))).is_ok()
            assert (await queue.dequeue()).id == "one"
            client.set(seq, 999999999999)
            with pytest.raises(Exception, match="sequence exhausted"):
                await queue.nack("one", requeue=True)
            assert (await queue.get_job("one")).id == "one"
            assert client.zcard(f"qk:tasks:leased:{{{name}}}:leases") == 1
            with pytest.raises(Exception, match="sequence exhausted"):
                await queue.enqueue(JobProtocol(id="two", name="probe"))
            assert await queue.get_job("two") is None
        finally:
            await queue.close()

    asyncio.run(scenario())


PROVIDER_CHILD = r"""
import asyncio, json, os, signal, sys, time
from pathlib import Path
from quadkit.contracts.infra.tasks import TaskQueueProtocol
from quadkit.di import Container
from quadkit.tasks import TasksModule
from quadkit.tasks.backends.redis_leased import RedisLeasedTaskQueue
from quadkit.tasks.config import TaskConfig
from quadkit.tasks.models.job import JobProtocol

mode, config_path, output = sys.argv[1:]

async def main():
    config = TaskConfig.from_yaml(config_path, env_override=False)
    provider = TasksModule.configure(config=config).providers[0]
    container = Container()
    await provider.register(container)
    queue = await container.resolve(TaskQueueProtocol)
    assert isinstance(queue, RedisLeasedTaskQueue)
    assert queue.lease_ms == 500
    assert provider.enable_scheduler is False
    calls = []
    async def handle(value):
        calls.append(value)
        if mode == 'crash':
            os.kill(os.getpid(), signal.SIGKILL)
    provider.register_handler('probe', handle)
    await provider.boot(container)
    try:
        assert provider.scheduler is None
        assert provider.worker_pool is not None
        if mode == 'produce':
            assert provider.worker_count == 0
            assert not provider.worker_pool.workers
            assert await provider.enqueue_job(JobProtocol(id='job', name='probe', kwargs={'value':'job'})) == 'job'
        else:
            assert provider.worker_count == 2
            assert len(provider.worker_pool.workers) == 2
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline:
                if calls and await queue.get_job('job') is None:
                    break
                await asyncio.sleep(.05)
            else:
                raise RuntimeError('job not settled')
            Path(output).write_text(json.dumps(calls))
    finally:
        await provider.shutdown()

asyncio.run(main())
"""


def test_configured_provider_processes_recover_after_worker_kill(
    local_redis, tmp_path: Path
) -> None:
    """YAML-configured producer and pool share work and recover a killed handler."""
    url, client = local_redis
    name = "qk-provider-" + uuid.uuid4().hex
    prefix = f"qk:tasks:leased:{{{name}}}"
    output = tmp_path / "calls.json"

    def run(mode: str, workers: int) -> subprocess.CompletedProcess[str]:
        config = tmp_path / f"{mode}.yaml"
        config.write_text(
            "tasks:\n  backend:\n    type: redis_leased\n"
            f"    redis_url: {url}\n    queue_name: {name}\n"
            "    redis_lease_seconds: 0.5\n"
            f"  worker:\n    worker_count: {workers}\n"
            "  scheduler:\n    enabled: false\n"
        )
        return subprocess.run(
            [sys.executable, "-c", PROVIDER_CHILD, mode, str(config), str(output)],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )

    producer = run("produce", 0)
    assert producer.returncode == 0, producer.stderr
    assert client.zcard(prefix + ":ready") == 1
    crashed = run("crash", 2)
    assert crashed.returncode == -9, crashed.stderr
    assert client.zcard(prefix + ":leases") == 1
    replacement = run("recover", 2)
    assert replacement.returncode == 0, replacement.stderr
    assert json.loads(output.read_text()) == ["job"]
    assert client.hlen(prefix + ":payloads") == 0
    assert client.zcard(prefix + ":leases") == 0
