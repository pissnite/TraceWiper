"""Pytest configuration for TraceWiper tests."""

from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_LOGGING_RULES", "qt.qpa.*=false")

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
TESTS = Path(__file__).resolve().parent
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))

import pytest  # noqa: E402

from media_factory import DEMO_MOV, STATIC_FFMPEG, STATIC_FFPROBE  # noqa: E402


@pytest.fixture(scope="session")
def demo_mov() -> Path:
    if DEMO_MOV is None or not DEMO_MOV.is_file():
        pytest.skip("Demo clip not provided (set TRACEWIPER_DEMO_MOV to a local video file)")
    return DEMO_MOV


@pytest.fixture
def static_ffmpeg_env(monkeypatch: pytest.MonkeyPatch) -> None:
    if not STATIC_FFMPEG.is_file() or not STATIC_FFPROBE.is_file():
        pytest.skip("Bundled FFmpeg is not present")
    monkeypatch.setenv("TRACEWIPER_FFMPEG", str(STATIC_FFMPEG))
    monkeypatch.setenv("TRACEWIPER_FFPROBE", str(STATIC_FFPROBE))
