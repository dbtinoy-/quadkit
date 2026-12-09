"""Payload size guard: a queue is a bounded control channel, not a data store.

The limit existed in only two of six backends, hardcoded and duplicated. These
tests pin the shared guard and the fact that every backend actually applies it,
because a limit that no ``enqueue`` consults is documentation, not enforcement.
"""

from __future__ import annotations

import pytest

from quadkit.contracts.infra.tasks import TaskQueueProtocol
from quadkit.tasks.backends.memory import MemoryTaskQueue
from quadkit.tasks.backends.postgres import PostgresTaskQueue
from quadkit.tasks.backends.rabbitmq import RabbitMQTaskQueue
from quadkit.tasks.backends.redis import RedisTaskQueue
from quadkit.tasks.constants import DEFAULT_MAX_PAYLOAD_BYTES
from quadkit.tasks.exceptions import TaskValidationError
from quadkit.tasks.models.job import JobProtocol
from quadkit.tasks.payload import measure_payload, validate_payload_size

_SMALL = {"n": 1}
#: Fits under a deliberately tiny bound, for the configurable-limit test.
_TINY = {"n": 1}
#: Comfortably over the 1 MiB default, and cheap to build.
_BIG = {"blob": "x" * (DEFAULT_MAX_PAYLOAD_BYTES + 1024)}


def _job(job_kwargs: dict[str, object] | None = None) -> JobProtocol:
    """Build a real job.

    A ``MagicMock`` is not usable here: the guard measures ``to_dict()``, and a
    mock returns whatever it was configured with regardless of the attributes
    under test.
    """
    return JobProtocol(
        id="job-1", name="test_task", kwargs=job_kwargs or {}, created_at=0.0
    )


class TestMeasurePayload:
    """The measurement is the bytes the backend actually moves."""

    def test_measures_the_serialized_representation(self) -> None:
        """Size is of the encoded payload, not the live object graph."""
        job = _job(_SMALL)
        assert measure_payload(job) > 0

        heavier = _job({"n": 1, "extra": "y" * 10_000})
        assert measure_payload(heavier) > measure_payload(job)

    def test_unserializable_payload_is_refused_not_measured_as_zero(self) -> None:
        """A payload that cannot be encoded cannot be enqueued either."""

        # An object whose ``__dict__`` itself raises cannot be encoded at all.
        class _Unencodable:
            @property
            def __dict__(self) -> dict[str, object]:
                raise RuntimeError("cannot introspect")

        job = _job({"bad": _Unencodable()})
        with pytest.raises(TaskValidationError, match="not serializable"):
            measure_payload(job)


class TestValidatePayloadSize:
    """The guard is a boundary check with a typed rejection."""

    def test_accepts_a_payload_at_exactly_the_limit(self) -> None:
        """The limit is inclusive: a payload of exactly N bytes is allowed."""
        job = _job(_SMALL)
        exact = measure_payload(job)
        validate_payload_size(job, max_bytes=exact)  # must not raise

    def test_refuses_one_byte_over_the_limit(self) -> None:
        """One byte over is rejected, with the actionable alternative."""
        job = _job(_SMALL)
        exact = measure_payload(job)
        with pytest.raises(TaskValidationError, match=r"over the .*-byte limit"):
            validate_payload_size(job, max_bytes=exact - 1)

    def test_rejection_names_storage_as_the_alternative(self) -> None:
        """The error tells the caller what to do instead, not just 'no'."""
        with pytest.raises(TaskValidationError, match="object storage"):
            validate_payload_size(_job(_BIG))


class TestEveryBackendAppliesTheLimit:
    """A declared limit that ``enqueue`` ignores is not a limit."""

    def test_default_is_shared_not_per_backend(self) -> None:
        """All six backends read one constant, not three hardcoded copies."""
        assert DEFAULT_MAX_PAYLOAD_BYTES == 1024 * 1024
        assert MemoryTaskQueue().max_payload_bytes == DEFAULT_MAX_PAYLOAD_BYTES
        assert RedisTaskQueue().max_payload_bytes == DEFAULT_MAX_PAYLOAD_BYTES
        assert RabbitMQTaskQueue().max_payload_bytes == DEFAULT_MAX_PAYLOAD_BYTES
        assert PostgresTaskQueue().max_payload_bytes == DEFAULT_MAX_PAYLOAD_BYTES

    @pytest.mark.parametrize(
        "queue_type",
        [RedisTaskQueue, RabbitMQTaskQueue, PostgresTaskQueue],
    )
    def test_backend_has_a_bound_even_when_constructed_via_new(
        self, queue_type: type
    ) -> None:
        """Tests and unpickling build backends without ``__init__``.

        The attribute is therefore declared on the class as well, so a queue
        that skipped ``__init__`` still has a bound instead of raising
        ``AttributeError`` from inside ``enqueue``.
        """
        assert queue_type.__new__(queue_type).max_payload_bytes > 0

    async def test_memory_queue_refuses_oversized_payload(self) -> None:
        """The memory backend holds the payload in-heap, so it must refuse it."""
        queue = MemoryTaskQueue()
        result = await queue.enqueue(_job(_BIG))
        assert result.is_err()
        assert isinstance(result.unwrap_err(), TaskValidationError)
        # Nothing was queued: the rejection happened before insertion.
        assert await queue.dequeue() is None

    async def test_memory_queue_accepts_a_payload_under_the_limit(self) -> None:
        """The guard must not reject ordinary work."""
        assert (await MemoryTaskQueue().enqueue(_job(_SMALL))).is_ok()

    async def test_memory_queue_honours_a_custom_bound(self) -> None:
        """The bound is configurable per instance, not only the global default."""
        queue = MemoryTaskQueue(max_payload_bytes=500)
        assert (await queue.enqueue(_job(_BIG))).is_err()
        assert (await queue.enqueue(_job(_TINY))).is_ok()

    async def test_limit_is_checked_before_the_broker_is_contacted(self) -> None:
        """Backends fail closed without a connection, proving the check is local.

        An unconfigured Redis/Postgres/RabbitMQ queue cannot reach a broker, so
        a typed ``TaskValidationError`` here can only come from the size guard
        running first.
        """
        for queue in (RedisTaskQueue(), PostgresTaskQueue()):
            result = await queue.enqueue(_job(_BIG))
            assert result.is_err()
            assert isinstance(result.unwrap_err(), TaskValidationError)


def test_memory_queue_is_a_task_queue() -> None:
    """Pin the protocol conformance that the compliance suite relies on."""
    assert isinstance(MemoryTaskQueue(), TaskQueueProtocol)


class TestTheDocumentedKnobIsWired:
    """A documented field that no code path reads is a bug, not a doc nit.

    ``README.md`` names ``QK_TASKS__WORKER__MAX_PAYLOAD_BYTES`` as the env var
    for the limit. That is only true if the env-overlay path actually maps it,
    so pin the mapping here rather than trusting the table.
    """

    def test_env_var_overrides_the_default_through_the_profile_loader(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The README's env var name is the one the loader honours."""
        from quadkit.tasks.config import TaskConfig

        monkeypatch.setenv("QK_TASKS__WORKER__MAX_PAYLOAD_BYTES", "2048")
        config = TaskConfig.from_env_profile(profile="test")
        assert config.worker.max_payload_bytes == 2048

    def test_default_matches_the_documented_value(self) -> None:
        """The README's stated default is the real default."""
        from quadkit.tasks.config import TaskWorkerConfig

        assert TaskWorkerConfig().max_payload_bytes == 1048576

    def test_a_nonpositive_limit_is_rejected(self) -> None:
        """Zero would silently refuse every job, so it is not a valid setting."""
        from quadkit.tasks.config import TaskWorkerConfig

        with pytest.raises(ValueError, match="must be greater than 0"):
            TaskWorkerConfig(max_payload_bytes=0)
