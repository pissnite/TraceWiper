#!/usr/bin/env python3
"""Fail if any TraceWiper source imports PIL.ImageMath (CVE-2026-137940 surface)."""

from __future__ import annotations

import ast
import sys
from pathlib import Path


def main(argv: list[str]) -> int:
    root = Path(argv[1]) if len(argv) > 1 else Path(__file__).resolve().parents[1] / "src"
    offenders: list[str] = []
    for path in sorted(root.rglob("*.py")):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (OSError, SyntaxError) as exc:
            print(f"could not parse {path}: {exc}", file=sys.stderr)
            return 1
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                if any("ImageMath" in alias.name for alias in node.names):
                    offenders.append(str(path))
            elif isinstance(node, ast.ImportFrom):
                if "ImageMath" in (node.module or "") or any(
                    "ImageMath" in alias.name for alias in node.names
                ):
                    offenders.append(str(path))
    if offenders:
        print("PIL.ImageMath imports are forbidden: " + ", ".join(sorted(set(offenders))), file=sys.stderr)
        return 1
    print("PIL.ImageMath import guard OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
