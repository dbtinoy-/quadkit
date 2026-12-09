"""Dead-letter snapshots must not be changed through caller-owned objects."""

import pytest

from quadkit.tasks.dlq.core import DeadLetterQueue, FailureRecord
from quadkit.tasks.models.job import JobProtocol


class BrokenCopy:
    """Value whose snapshot fails."""

    def __deepcopy__(self, memo):
        """Simulate a copy failure."""
        raise RuntimeError("copy failed")


def test_add_get_list_and_retry_are_independent_snapshots():
    """Changes to inputs and returned records cannot alter the stored job."""
    job = JobProtocol(id="one", name="work", kwargs={"nested": {"x": [1]}})
    metadata = {"nested": [2]}
    queue = DeadLetterQueue()
    queue.add(job, "failed", detail=metadata)
    job.id = "other"
    job.kwargs["nested"]["x"].append(3)
    metadata["nested"].append(4)
    loaded = queue.get("one")
    assert loaded.job.id == "one"
    assert loaded.job.kwargs == {"nested": {"x": [1]}}
    assert loaded.metadata == {"detail": {"nested": [2]}}
    loaded.job.kwargs["nested"]["x"].append(9)
    queue.list_failed()[0].metadata["detail"]["nested"].append(9)
    retry = queue.retry("one")
    assert retry.id == "one"
    assert retry.kwargs == {"nested": {"x": [1]}}
    assert queue.size == 0


def test_failed_copy_cannot_evict_or_replace_existing_record():
    """Prepare the snapshot before any mutation or eviction."""
    queue = DeadLetterQueue(max_size=1)
    queue.add(JobProtocol(id="one", name="work"), "failed")
    with pytest.raises(RuntimeError, match="copy failed"):
        queue.add(JobProtocol(id="two", name="work"), "failed", broken=BrokenCopy())
    assert queue.get("one") is not None
    assert queue.size == 1
    with pytest.raises(RuntimeError, match="copy failed"):
        queue.add(JobProtocol(id="one", name="work"), "failed", broken=BrokenCopy())
    assert queue.get("one") is not None


def test_serialization_roundtrip_does_not_share_mutable_fields():
    """Dictionary serialization isolates nested mutable objects."""
    record = FailureRecord(
        JobProtocol(id="id", name="work", kwargs={"values": [1]}),
        "failed",
        metadata={"a": [2]},
    )
    data = record.to_dict()
    data["job_kwargs"]["values"].append(7)
    data["metadata"]["a"].append(8)
    assert record.job.kwargs == {"values": [1]}
    assert record.metadata == {"a": [2]}
    restored = FailureRecord.from_dict(data)
    data["job_kwargs"]["values"].append(9)
    data["metadata"]["a"].append(9)
    assert restored.job.kwargs == {"values": [1, 7]}
    assert restored.metadata == {"a": [2, 8]}
