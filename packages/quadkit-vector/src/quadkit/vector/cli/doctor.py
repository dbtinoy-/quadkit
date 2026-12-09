"""CLI doctor checks for quadkit-vector."""

from __future__ import annotations

import os


def check_vector_configured() -> dict[str, object]:
    """Check whether a vector store backend env var is set.

    Returns:
        A DoctorCheckResult-compatible dict.
    """
    backend = os.getenv("VECTOR_BACKEND") or os.getenv("VECTOR_STORE_BACKEND")
    if not backend:
        return {
            "status": "warning",
            "message": "VECTOR_BACKEND not set — vector store may use defaults",
        }
    return {"status": "ok", "message": f"Vector backend configured: {backend}"}
