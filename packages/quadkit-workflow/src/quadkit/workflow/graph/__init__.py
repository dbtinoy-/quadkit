"""Workflow graph primitives."""

from __future__ import annotations

import importlib
from typing import Any

_LAZY_IMPORTS = {
    "AbstractWorkflowNode": ("quadkit.workflow.graph.node", "AbstractWorkflowNode"),
    "NodeExecutionPolicy": ("quadkit.workflow.graph.policy", "NodeExecutionPolicy"),
    "NodeType": ("quadkit.workflow.graph.node", "NodeType"),
    "WorkflowBuilder": ("quadkit.workflow.graph.builder", "WorkflowBuilder"),
    "WorkflowEdge": ("quadkit.workflow.graph.edge", "WorkflowEdge"),
    "WorkflowEngine": ("quadkit.workflow.graph.engine", "WorkflowEngine"),
    "WorkflowState": ("quadkit.workflow.graph.state", "WorkflowState"),
}


def __getattr__(name: str) -> Any:
    if name not in _LAZY_IMPORTS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_path, attr = _LAZY_IMPORTS[name]
    value = getattr(importlib.import_module(module_path), attr)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(__all__) | set(_LAZY_IMPORTS))


__all__ = [
    "AbstractWorkflowNode",
    "NodeExecutionPolicy",
    "NodeType",
    "WorkflowBuilder",
    "WorkflowEdge",
    "WorkflowEngine",
    "WorkflowState",
]
