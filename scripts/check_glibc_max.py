#!/usr/bin/env python3
"""Fail if bundled ELF files require a newer glibc symbol version than allowed."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ELF_MAGIC = b"\x7fELF"
GLIBC_RE = re.compile(r"GLIBC_(\d+(?:\.\d+)+)")
REQUIRED_NAMES = {
    "ffmpeg",
    "ffprobe",
    "jpegtran",
    "libjpeg.so.62",
    "libavcodec.so.63",
    "libavformat.so.63",
    "libavutil.so.61",
    "tracewiper",
}


def version_tuple(value: str) -> tuple[int, ...]:
    return tuple(int(part) for part in value.split("."))


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(f"usage: {argv[0]} DIRECTORY [MAX_GLIBC_VERSION]", file=sys.stderr)
        return 2
    objdump = shutil.which("objdump")
    if not objdump:
        print("glibc check FAILED: objdump is not available", file=sys.stderr)
        return 1
    root = Path(argv[1])
    if not root.is_dir():
        print(f"glibc check FAILED: directory not found: {root}", file=sys.stderr)
        return 1
    max_allowed = argv[2] if len(argv) > 2 else "2.34"
    max_tuple = version_tuple(max_allowed)
    offenders: list[tuple[str, str, str]] = []
    failures: list[str] = []
    seen_names: set[str] = set()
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
                proc = subprocess.run(
                    [objdump, "-T", str(path)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    errors="replace",
                    check=False,
                )
            except OSError as exc:
                failures.append(f"{path}: {exc}")
                continue
            if proc.returncode != 0:
                failures.append(f"{path}: objdump failed ({proc.returncode})")
                continue
            versions = GLIBC_RE.findall(proc.stdout)
            if not versions:
                # Data-only or statically linked ELF objects (for example ICU
                # data tables) have no GLIBC dependency. If they have undefined
                # dynamic symbols but no GLIBC versions, fail closed.
                if any("*UND*" in line for line in proc.stdout.splitlines()):
                    failures.append(
                        f"{path}: undefined symbols but no GLIBC symbol versions found"
                    )
                    continue
                scanned += 1
                seen_names.add(name)
                continue
            scanned += 1
            seen_names.add(name)
            highest = max(versions, key=version_tuple)
            if version_tuple(highest) > max_tuple:
                offenders.append((str(path.relative_to(root)), highest, max_allowed))
    missing_required = sorted(REQUIRED_NAMES - seen_names)
    if missing_required:
        failures.append("required ELF files not scanned: " + ", ".join(missing_required))
    if scanned < len(REQUIRED_NAMES):
        failures.append(
            f"only {scanned} ELF files scanned (expected at least {len(REQUIRED_NAMES)})"
        )
    if offenders or failures:
        for rel, highest, allowed in offenders:
            print(f"GLIBC {highest} > {allowed}: {rel}", file=sys.stderr)
        for failure in failures[:20]:
            print(f"failure: {failure}", file=sys.stderr)
        return 1
    print(f"glibc check OK: {scanned} ELF files require <= {max_allowed}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
