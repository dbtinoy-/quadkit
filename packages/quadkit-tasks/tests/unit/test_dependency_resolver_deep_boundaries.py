"""Deep graphs and exceptional registration preserve resolver invariants."""

import pytest

from quadkit.tasks.exceptions import TaskDependencyCycleError
from quadkit.tasks.scheduling.dependency_resolver import DependencyResolver


def test_long_chain_cycle_detection_without_recursive_or_quadratic_paths():
    """A deep cycle reports the complete path and rolls back the changed edge."""
    resolver = DependencyResolver()
    n = 30_000
    resolver._graph = {str(i): [str(i + 1)] for i in range(n - 1)}
    resolver._graph[str(n - 1)] = []
    assert resolver._find_cycle() == []
    with pytest.raises(TaskDependencyCycleError) as exc:
        resolver.register(str(n - 1), ["0"])
    cycle = exc.value.cycle
    assert len(cycle) == n + 1
    assert cycle[0] == cycle[-1]
    assert resolver._graph[str(n - 1)] == []


def test_unexpected_validation_error_rolls_back_edges_and_placeholders(monkeypatch):
    """Any traversal failure leaves the previous graph intact."""
    resolver = DependencyResolver()
    resolver.register("existing", ["old"])
    before = resolver.get_all()

    def fail():
        raise RuntimeError("validation failed")

    monkeypatch.setattr(resolver, "_find_cycle", fail)
    with pytest.raises(RuntimeError, match="validation failed"):
        resolver.register("existing", ["new"])
    assert resolver.get_all() == before
    with pytest.raises(RuntimeError, match="validation failed"):
        resolver.register("brand-new", ["new"])
    assert resolver.get_all() == before


def test_removal_keeps_incoming_dependency_references():
    """Removing a node does not silently remove another job's dependencies."""
    resolver = DependencyResolver()
    resolver.register("a", ["b"])
    resolver.remove("b")
    assert resolver.get_all() == {"a": ["b"]}
    with pytest.raises(TaskDependencyCycleError):
        resolver.register("b", ["a"])
