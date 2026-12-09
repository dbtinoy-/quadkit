"""Shared test configuration and fixtures."""

from pathlib import Path
import sys

# Split unit suites import their shared mocks by module name.
_UNIT_TESTS = str(Path(__file__).parent / "unit")
if _UNIT_TESTS not in sys.path:
    sys.path.insert(0, _UNIT_TESTS)
