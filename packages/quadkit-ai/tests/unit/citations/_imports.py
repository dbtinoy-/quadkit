"""Tests for citation and source tracking."""

import pytest
pytest.importorskip("quadkit.ai.rag", reason="quadkit-ai-rag not installed")

from quadkit.ai.rag.citations.core import (
    Citation,
    CitationStyle,
    CitationTracker,
    CitedResponse,
    Source,
    SourceType,
)
