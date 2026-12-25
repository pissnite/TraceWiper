"""Locate bundled resource files in development and PyInstaller builds."""

from __future__ import annotations

import sys
from pathlib import Path


def resource_path(name: str) -> Path:
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        base = Path(meipass)
        candidates += [base / "resources" / name, base / "tracewiper" / "resources" / name, base / name]
    candidates.append(Path(__file__).resolve().parents[1] / "resources" / name)
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return candidates[-1]
