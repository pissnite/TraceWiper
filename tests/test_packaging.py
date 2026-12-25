"""Packaging and bundled-runtime tests."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from media_factory import DEMO_MOV, ROOT, STATIC_FFMPEG, STATIC_FFPROBE

APPIMAGE = ROOT / "dist" / "TraceWiper-x86_64.AppImage"


def _run(cmd: list[str], *, env: dict[str, str] | None = None, timeout: float = 180) -> subprocess.CompletedProcess:
    full_env = os.environ.copy()
    if env:
        full_env.update(env)
    return subprocess.run(
        [str(c) for c in cmd],
        cwd=str(ROOT),
        env=full_env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        timeout=timeout,
    )


def _require_demo() -> Path:
    if DEMO_MOV is None or not DEMO_MOV.is_file():
        pytest.skip("Demo clip not provided (set TRACEWIPER_DEMO_MOV to a local video file)")
    return DEMO_MOV


def test_source_self_test_with_system_ffmpeg() -> None:
    demo = _require_demo()
    proc = _run([sys.executable, "app.py", "--self-test", str(demo)], timeout=180)
    assert proc.returncode == 0, proc.stdout
    assert "image clean (PNG lossless): OK" in proc.stdout
    assert "image clean (JPEG lossless): OK" in proc.stdout
    assert "image clean (AVIF re-encode): OK" in proc.stdout
    assert "image clean (HEIC re-encode): OK" in proc.stdout
    assert "video clean (lossless): OK" in proc.stdout
    assert "video clean (deep): OK" in proc.stdout
    assert "video convert (MP4): OK" in proc.stdout
    assert "SELFTEST OK" in proc.stdout


def test_source_self_test_with_bundled_static_ffmpeg() -> None:
    demo = _require_demo()
    if not STATIC_FFMPEG.is_file() or not STATIC_FFPROBE.is_file():
        pytest.skip("Bundled FFmpeg is not present")
    proc = _run(
        [sys.executable, "app.py", "--self-test", str(demo)],
        env={"TRACEWIPER_FFMPEG": str(STATIC_FFMPEG), "TRACEWIPER_FFPROBE": str(STATIC_FFPROBE)},
        timeout=180,
    )
    assert proc.returncode == 0, proc.stdout
    assert str(STATIC_FFMPEG) in proc.stdout
    assert "SELFTEST OK" in proc.stdout


@pytest.mark.packaging
def test_appimage_contains_bundled_helpers(tmp_path: Path) -> None:
    if not APPIMAGE.is_file():
        pytest.skip("AppImage has not been built yet")
    proc = subprocess.run(
        [str(APPIMAGE), "--appimage-extract"],
        cwd=str(tmp_path),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        timeout=120,
    )
    assert proc.returncode == 0, proc.stdout[-2000:]
    root = tmp_path / "squashfs-root"
    internal = root / "usr" / "bin" / "_internal"
    assert (internal / "bin" / "ffmpeg").is_file()
    assert (internal / "bin" / "ffprobe").is_file()
    assert (internal / "lib" / "libavcodec.so.63").is_file()
    assert (internal / "lib" / "libavformat.so.63").is_file()
    assert (internal / "bin" / "jpegtran").is_file()
    assert (internal / "bin" / "libjpeg.so.62").is_file()
    assert (internal / "resources" / "tracewiper-512.png").is_file()
    assert (internal / "resources" / "check.png").is_file()
    assert (internal / "resources" / "check-light.png").is_file()
    assert (internal / "licenses" / "GPLv3.txt").is_file()
    assert (internal / "licenses" / "LGPL-3.0.txt").is_file()
    assert (internal / "licenses" / "LICENSE").is_file()
    assert (internal / "licenses" / "THIRD_PARTY_NOTICES.md").is_file()
    assert (root / "AppRun").is_file()
    assert (root / "tracewiper.desktop").is_file()
    assert (root / "tracewiper.png").is_file()


@pytest.mark.packaging
def test_appimage_version_and_self_test() -> None:
    if not APPIMAGE.is_file():
        pytest.skip("AppImage has not been built yet")
    demo = _require_demo()
    assert os.access(APPIMAGE, os.X_OK)
    version = _run([APPIMAGE, "--appimage-extract-and-run", "--version"], timeout=90)
    assert version.returncode == 0, version.stdout
    assert "TraceWiper 1.0.1" in version.stdout

    proc = _run([APPIMAGE, "--appimage-extract-and-run", "--self-test", str(demo)], timeout=240)
    assert proc.returncode == 0, proc.stdout
    assert "image clean (PNG lossless): OK" in proc.stdout
    assert "image clean (AVIF re-encode): OK" in proc.stdout
    assert "image clean (HEIC re-encode): OK" in proc.stdout
    assert "video clean (lossless): OK" in proc.stdout
    assert "video clean (deep): OK" in proc.stdout
    assert "video convert (MP4): OK" in proc.stdout
    assert "SELFTEST OK" in proc.stdout


@pytest.mark.packaging
def test_appimage_gui_smoke_offscreen_and_native() -> None:
    if not APPIMAGE.is_file():
        pytest.skip("AppImage has not been built yet")
    offscreen = _run(
        [APPIMAGE, "--appimage-extract-and-run", "--smoke-test"],
        env={"QT_QPA_PLATFORM": "offscreen"},
        timeout=90,
    )
    assert offscreen.returncode == 0, offscreen.stdout

    if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
        env = os.environ.copy()
        env.pop("QT_QPA_PLATFORM", None)
        native = subprocess.run(
            [str(APPIMAGE), "--appimage-extract-and-run", "--smoke-test"],
            cwd=str(ROOT),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            timeout=90,
        )
        assert native.returncode == 0, native.stdout


def test_source_self_test_without_demo_exercises_video_pipeline() -> None:
    import shutil

    env: dict[str, str] = {}
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        if not STATIC_FFMPEG.is_file() or not STATIC_FFPROBE.is_file():
            pytest.skip("Neither system FFmpeg nor bundled FFmpeg is available")
        env["TRACEWIPER_FFMPEG"] = str(STATIC_FFMPEG)
        env["TRACEWIPER_FFPROBE"] = str(STATIC_FFPROBE)
    vendor_jpegtran = ROOT / "vendor" / "jpegtran"
    if shutil.which("jpegtran") is None and vendor_jpegtran.is_file():
        env["TRACEWIPER_JPEGTRAN"] = str(vendor_jpegtran)
        vendor_lib = str(ROOT / "vendor")
        old_ld = os.environ.get("LD_LIBRARY_PATH", "")
        env["LD_LIBRARY_PATH"] = vendor_lib + (":" + old_ld if old_ld else "")
    proc = _run([sys.executable, "app.py", "--self-test"], env=env or None, timeout=180)
    assert proc.returncode == 0, proc.stdout
    assert "video clean (lossless): OK" in proc.stdout
    assert "video clean (deep): OK" in proc.stdout
    assert "video convert (MP4): OK" in proc.stdout
    assert "PIL.ImageMath is not imported: OK" in proc.stdout
    assert "SELFTEST OK" in proc.stdout


def test_requirements_lock_matches_pinned_python_and_essentials() -> None:
    lock = (ROOT / "requirements.lock").read_text(encoding="utf-8")
    assert "pip-compile with Python 3.13" in lock
    assert "pyside6-essentials==" in lock
    assert "pyside6-webengine" not in lock
    requirements = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    assert "PySide6-Essentials==" in requirements
    assert "PySide6==" not in requirements


def test_source_never_imports_pil_imagemath() -> None:
    import ast

    src = ROOT / "src"
    offenders = []
    for path in src.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                if any("ImageMath" in alias.name for alias in node.names):
                    offenders.append(str(path.relative_to(ROOT)))
            elif isinstance(node, ast.ImportFrom):
                if "ImageMath" in (node.module or "") or any(
                    "ImageMath" in alias.name for alias in node.names
                ):
                    offenders.append(str(path.relative_to(ROOT)))
    assert offenders == []
