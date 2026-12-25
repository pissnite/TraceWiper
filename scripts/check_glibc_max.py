#!/usr/bin/env python3
"""Fail if bundled ELF files require a newer glibc symbol version than allowed."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

ELF_MAGIC = b"\x7fELF"
GLIBC_RE = re.compile(r"GLIBC_(\d+(?:\.\d+)+)")


def version_tuple(value: str) -> tuple[int, ...]:
    return tuple(int(part) for part in value.split("."))


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(f"usage: {argv[0]} DIRECTORY [MAX_GLIBC_VERSION]", file=sys.stderr)
        return 2
    root = Path(argv[1])
    max_allowed = argv[2] if len(argv) > 2 else "2.34"
    max_tuple = version_tuple(max_allowed)
    offenders: list[tuple[str, str, str]] = []
    scanned = 0
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            path = Path(dirpath) / name
            if path.is_symlink() or not path.is_file():
                continue
            try:
                with open(path, "rb") as handle:
                    if handle.read(4) != ELF_MAGIC:
                        continue
                output = subprocess.run(
                    ["objdump", "-T", str(path)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    errors="replace",
                    check=False,
                ).stdout
            except OSError:
                continue
            versions = GLIBC_RE.findall(output)
            if not versions:
                continue
            scanned += 1
            highest = max(versions, key=version_tuple)
            if version_tuple(highest) > max_tuple:
                offenders.append((str(path.relative_to(root)), highest, max_allowed))
    if offenders:
        for rel, highest, allowed in offenders:
            print(f"GLIBC {highest} > {allowed}: {rel}", file=sys.stderr)
        return 1
    print(f"glibc check OK: {scanned} ELF files require <= {max_allowed}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
