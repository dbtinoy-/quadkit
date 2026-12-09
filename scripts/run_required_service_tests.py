"""Fail when required integration files are empty, skipped or deselected.

This is a CI evidence gate, not proof of a particular deployment or backend.
Pass each required file with --require, then pytest arguments after --.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

import pytest


class RequiredServiceCases:
    def __init__(self, paths: list[Path]) -> None:
        self.required = set(paths)
        self.node_paths: dict[str, Path] = {}
        self.passed: dict[Path, int] = dict.fromkeys(self.required, 0)
        self.skipped: dict[Path, int] = dict.fromkeys(self.required, 0)
        self.deselected: dict[Path, int] = dict.fromkeys(self.required, 0)
        self.problems: list[str] = []

    def pytest_deselected(self, items: list[pytest.Item]) -> None:
        for item in items:
            path = item.path.resolve()
            if path in self.required:
                self.deselected[path] += 1

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        self.node_paths = {item.nodeid: item.path.resolve() for item in session.items}

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        path = self.node_paths.get(report.nodeid)
        if path not in self.required:
            return
        assert path is not None
        if report.skipped or hasattr(report, "wasxfail"):
            self.skipped[path] += 1
        elif report.when == "call" and report.passed:
            self.passed[path] += 1

    def pytest_sessionfinish(self, session: pytest.Session) -> None:
        for path in sorted(self.required):
            if not self.passed[path] or self.skipped[path] or self.deselected[path]:
                self.problems.append(
                    f"{path}: {self.passed[path]} passed, {self.skipped[path]} skipped, "
                    f"{self.deselected[path]} deselected"
                )
        if self.problems:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED

    def pytest_terminal_summary(
        self, terminalreporter: pytest.TerminalReporter
    ) -> None:
        if self.problems:
            terminalreporter.write_sep("=", "required service test evidence missing")
            for problem in self.problems:
                terminalreporter.write_line(problem)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--require", action="append", required=True, metavar="FILE")
    parser.add_argument("pytest_args", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    paths = [Path(value).resolve() for value in args.require]
    if len(paths) != len(set(paths)) or any(not path.is_file() for path in paths):
        parser.error("required paths must be distinct existing files")
    pytest_args = args.pytest_args
    if pytest_args and pytest_args[0] == "--":
        pytest_args = pytest_args[1:]
    if any(
        "::" in arg and Path(arg.split("::", 1)[0]).resolve() in paths
        for arg in pytest_args
    ):
        parser.error("select whole required files, not individual test nodes")
    return int(pytest.main(pytest_args, plugins=[RequiredServiceCases(paths)]))


if __name__ == "__main__":
    sys.exit(main())
