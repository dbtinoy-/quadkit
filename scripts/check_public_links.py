#!/usr/bin/env python3
"""Check inline Markdown links and images in an exported repository.

Simple local inline ``[label](target)`` and ``![label](target)`` targets in
Markdown files are checked using regular expressions, not a Markdown parser.
Fenced and inline code is ignored. Relative paths must stay inside this tree;
Markdown fragments use an approximation of GitHub heading slugs. External URLs,
reference-style links, HTML, complex/nested syntax and generated-site routes are
not validated. This is a scoped regression gate, not a complete link audit.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import sys
from urllib.parse import unquote, urlsplit

EXCLUDED = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
}
LINK = re.compile(r"!?\[(?:[^\[\]\n]|\n(?![ \t]*\n))*\]\(([^)]*)\)")
CODE = re.compile(r"`(?:(?!\n[ \t]*\n)[^`])*`")
FENCE = re.compile(r"^\s*(`{3,}|~{3,})")
HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
ANCHOR = re.compile(r"<a\s+[^>]*(?:name|id)=[\"']([^\"']+)[\"']", re.IGNORECASE)
SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]*:")


def _mask_code(text: str) -> str:
    def mask(value: str) -> str:
        return re.sub(r"[^\n]", " ", value)

    parts = []
    marker: str | None = None
    for line in text.splitlines(keepends=True):
        match = FENCE.match(line)
        if match:
            token = match.group(1)
            if marker is None:
                marker = token
            elif token[0] == marker[0] and len(token) >= len(marker):
                marker = None
            parts.append(mask(line))
        elif marker is not None:
            parts.append(mask(line))
        else:
            parts.append(line)
    return CODE.sub(lambda match: mask(match.group(0)), "".join(parts))


def anchors(path: Path) -> set[str]:
    text = path.read_text(encoding="utf-8")
    # Mask fences but not inline code: GitHub includes inline-code text in slugs.
    lines = []
    marker: str | None = None
    for line in text.splitlines():
        match = FENCE.match(line)
        if match:
            token = match.group(1)
            if marker is None:
                marker = token
            elif token[0] == marker[0] and len(token) >= len(marker):
                marker = None
        elif marker is None:
            lines.append(line)
    seen: dict[str, int] = {}
    found: set[str] = set()
    for line in lines:
        found.update(ANCHOR.findall(line))
        heading = HEADING.match(line)
        if not heading:
            continue
        value = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading.group(2))
        value = re.sub(r"<[^>]+>", "", value).replace("*", "").replace("`", "")
        slug = re.sub(r"\s", "-", re.sub(r"[^\w\s-]", "", value.lower().strip()))
        if slug:
            count = seen.get(slug, 0)
            seen[slug] = count + 1
            found.add(slug if count == 0 else f"{slug}-{count}")
    return found


def scan(root: Path) -> tuple[list[str], int, int]:
    root = root.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("public root must be a directory")
    findings: list[str] = []
    checked = 0
    pages = 0
    cache: dict[Path, set[str]] = {}
    for path in sorted(root.rglob("*.md")):
        if set(path.relative_to(root).parts[:-1]) & EXCLUDED:
            continue
        if not path.resolve().is_relative_to(root):
            findings.append(f"{path.relative_to(root)}: source escapes public root")
            continue
        pages += 1
        text = _mask_code(path.read_text(encoding="utf-8"))
        for match in LINK.finditer(text):
            target_text = match.group(1).strip()
            if not target_text:
                findings.append(
                    f"{path.relative_to(root)}:{text.count(chr(10), 0, match.start()) + 1}: empty target"
                )
                continue
            raw = target_text.split(maxsplit=1)[0]
            if SCHEME.match(raw) or raw.startswith("//"):
                continue
            checked += 1
            line = text.count("\n", 0, match.start()) + 1
            prefix = f"{path.relative_to(root)}:{line}: {raw}"
            parts = urlsplit(raw)
            relative = unquote(parts.path)
            fragment = unquote(parts.fragment)
            # A leading slash is a site route, not a repository-relative path;
            # reject rather than invent how a renderer maps it.
            if relative.startswith("/"):
                findings.append(f"{prefix}: root-absolute route is unsupported")
                continue
            target = (path.parent / relative).resolve() if relative else path.resolve()
            if not target.is_relative_to(root):
                findings.append(f"{prefix}: target escapes public root")
                continue
            if target.is_dir() and fragment:
                target = next(
                    (
                        p
                        for p in (target / "README.md", target / "index.md")
                        if p.is_file()
                    ),
                    target,
                ).resolve()
                if not target.is_relative_to(root):
                    findings.append(f"{prefix}: target escapes public root")
                    continue
            if not target.exists():
                findings.append(f"{prefix}: missing target")
                continue
            if fragment and target.suffix.lower() in {".md", ".mdx"}:
                if target not in cache:
                    cache[target] = anchors(target)
                if fragment not in cache[target]:
                    findings.append(f"{prefix}: missing anchor")
            elif fragment and target.is_dir():
                findings.append(f"{prefix}: cannot check directory anchor")
    return findings, checked, pages


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    try:
        findings, checked, pages = scan(args.root)
    except (OSError, UnicodeError, ValueError) as exc:
        print(f"public link scan failed: {exc}", file=sys.stderr)
        return 1
    for finding in findings:
        print(finding)
    print(
        f"public links: {checked} local inline occurrences in {pages} Markdown files; {len(findings)} findings"
    )
    return int(bool(findings) or pages == 0)


if __name__ == "__main__":
    raise SystemExit(main())
