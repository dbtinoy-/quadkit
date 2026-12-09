#!/usr/bin/env python3
"""Reject colliding file ownership in a set of public wheels.

Installation order cannot safely resolve collisions: uninstalling either owner
may delete the other distribution's file. Run against *all* candidate wheels,
not just an installed environment, before the wheel-only rehearsal.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from pathlib import Path, PurePosixPath
import sys
from zipfile import BadZipFile, ZipFile


def wheel_findings(directory: Path) -> list[str]:
    """Return malformed archive and duplicate installed-path findings."""
    wheels = sorted(directory.glob("*.whl"))
    if not wheels:
        return ["no wheel files found"]
    owners: dict[str, list[str]] = defaultdict(list)
    problems: list[str] = []
    for wheel in wheels:
        try:
            with ZipFile(wheel) as archive:
                seen: set[str] = set()
                for entry in archive.infolist():
                    if entry.is_dir():
                        continue
                    name = entry.filename
                    path = PurePosixPath(name)
                    if (
                        name.startswith("/")
                        or "\\" in name
                        or any(part in {".", ".."} for part in name.split("/"))
                        or str(path) != name
                    ):
                        problems.append(f"{wheel.name}: unsafe path {name!r}")
                        continue
                    if name in seen:
                        problems.append(f"{wheel.name}: duplicate entry {name}")
                        continue
                    seen.add(name)
                    # Wheels can place files under .data/purelib or .data/platlib
                    # which installers move into the import root. Normalize those
                    # schemes so an archive-path difference cannot hide a collision.
                    parts = name.split("/")
                    if len(parts) >= 3 and parts[0].endswith(".data"):
                        scheme = parts[1]
                        if scheme in {"purelib", "platlib"}:
                            name = "/".join(parts[2:])
                        else:
                            name = f"@{scheme}/" + "/".join(parts[2:])
                    owners[name].append(wheel.name)
        except (BadZipFile, OSError):
            problems.append(f"{wheel.name}: invalid wheel archive")
    for name, files in sorted(owners.items()):
        if len(files) > 1:
            problems.append(f"{name}: owned by {', '.join(files)}")
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "directory", type=Path, help="directory containing candidate wheels"
    )
    args = parser.parse_args()
    findings = wheel_findings(args.directory)
    if findings:
        for finding in findings:
            print(finding, file=sys.stderr)
        return 1
    print("wheel ownership: no duplicate archive paths")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
