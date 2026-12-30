"""Packaging and bundled-runtime tests."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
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
    assert "metadata inspector (before/after diff): OK" in proc.stdout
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
    assert "TraceWiper 1.1.0" in version.stdout

    proc = _run([APPIMAGE, "--appimage-extract-and-run", "--self-test", str(demo)], timeout=240)
    assert proc.returncode == 0, proc.stdout
    assert "image clean (PNG lossless): OK" in proc.stdout
    assert "image clean (AVIF re-encode): OK" in proc.stdout
    assert "image clean (HEIC re-encode): OK" in proc.stdout
    assert "video clean (lossless): OK" in proc.stdout
    assert "video clean (deep): OK" in proc.stdout
    assert "video convert (MP4): OK" in proc.stdout
    assert "metadata inspector (before/after diff): OK" in proc.stdout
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


@pytest.mark.packaging
def test_appimage_normal_launch_stays_alive_without_traceback(tmp_path: Path) -> None:
    if not APPIMAGE.is_file():
        pytest.skip("AppImage has not been built yet")
    env = os.environ.copy()
    env["QT_QPA_PLATFORM"] = "offscreen"
    env.pop("TRACEWIPER_SMOKE_TEST", None)
    log_path = tmp_path / "launch.log"
    with open(log_path, "w", encoding="utf-8", errors="replace") as log_handle:
        proc = subprocess.Popen(
            [str(APPIMAGE), "--appimage-extract-and-run"],
            cwd=str(ROOT),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        pgid = proc.pid
        try:
            time.sleep(4)
            alive = proc.poll() is None
            for sig, wait_seconds in ((signal.SIGTERM, 2), (signal.SIGKILL, 5)):
                try:
                    os.killpg(pgid, sig)
                except OSError:
                    pass
                try:
                    proc.wait(timeout=wait_seconds)
                except subprocess.TimeoutExpired:
                    continue
                # The process leader may exit while a child in the group still
                # holds resources; always send the final SIGKILL to the group.
                if sig == signal.SIGTERM:
                    try:
                        os.killpg(pgid, signal.SIGKILL)
                    except OSError:
                        pass
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
                    break
        finally:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except OSError:
                pass
            if proc.poll() is None:
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
    output = log_path.read_text(encoding="utf-8", errors="replace")
    assert alive, f"AppImage exited during normal startup: {output}"
    assert "Traceback" not in output
    assert "NameError" not in output
    assert "Failed to execute script" not in output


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
    assert "production protocol whitelist: file,crypto,data" in proc.stdout
    assert "video file probe (strict protocol whitelist): OK" in proc.stdout
    assert "video clean (lossless): OK" in proc.stdout
    assert "video clean (deep): OK" in proc.stdout
    assert "video convert (MP4): OK" in proc.stdout
    assert "metadata inspector (before/after diff): OK" in proc.stdout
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


def test_glibc_checker_derives_minimum_from_required_set(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib.util
    from types import SimpleNamespace

    script = ROOT / "scripts" / "check_glibc_max.py"
    spec = importlib.util.spec_from_file_location("check_glibc_max", script)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    for name in ("a", "b", "c"):
        (tmp_path / name).write_bytes(b"\x7fELF")
    monkeypatch.setattr(mod, "REQUIRED_NAMES", {"a", "b"})
    monkeypatch.setattr(mod.shutil, "which", lambda _name: "/usr/bin/objdump")
    monkeypatch.setattr(
        mod.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=0,
            stdout="0000000000000000      DF *UND*\t0000000000000000 GLIBC_2.34\n",
        ),
    )
    assert mod.main(["check_glibc_max.py", str(tmp_path), "2.34"]) == 0
    monkeypatch.setattr(mod.shutil, "which", lambda _name: None)
    assert mod.main(["check_glibc_max.py", str(tmp_path), "2.34"]) == 1


def test_imagemath_guard_script_and_runtime(tmp_path: Path) -> None:
    import subprocess as sp

    ok = sp.run(
        [sys.executable, "scripts/check_no_imagemath.py"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
    )
    assert ok.returncode == 0, ok.stderr
    bad_dir = tmp_path / "src"
    bad_dir.mkdir()
    (bad_dir / "bad.py").write_text("from PIL import ImageMath\n", encoding="utf-8")
    bad = sp.run(
        [sys.executable, "scripts/check_no_imagemath.py", str(bad_dir)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
    )
    assert bad.returncode == 1
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src")
    runtime = sp.run(
        [sys.executable, "-c", "import sys, tracewiper.core; assert 'PIL.ImageMath' not in sys.modules"],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
    )
    assert runtime.returncode == 0, runtime.stderr
    lock = (ROOT / "requirements-audit.lock").read_text(encoding="utf-8")
    assert "pip-audit==2.10.1" in lock and "--hash=sha256:" in lock


def test_protocol_whitelist_default_is_strict() -> None:
    import inspect

    from tracewiper.core import tools

    assert tools.DEFAULT_PROTOCOL_WHITELIST == "file,crypto,data"
    assert inspect.signature(tools.run_ffmpeg).parameters["protocol_whitelist"].default == "file,crypto,data"


def test_source_gui_launch_via_env_smoke_without_cli_flag() -> None:
    # Regression: normal launch evaluates env_value("TRACEWIPER_SMOKE_TEST")
    # outside --smoke-test short-circuiting; it must be importable at module scope.
    proc = _run(
        [sys.executable, "app.py"],
        env={"QT_QPA_PLATFORM": "offscreen", "TRACEWIPER_SMOKE_TEST": "1"},
        timeout=90,
    )
    assert proc.returncode == 0, proc.stdout
    assert "NameError" not in proc.stdout
