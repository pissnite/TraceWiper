"""Tool discovery and safe subprocess helpers."""

from __future__ import annotations

import json
import math
import os
import resource
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence


class ToolError(RuntimeError):
    """Raised when a required external tool cannot be found or fails to launch."""


def _bundle_dirs(*, include_appdir: bool = True) -> list[Path]:
    dirs: list[Path] = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            base = Path(meipass)
            dirs += [base / "bin", base]
        exe_dir = Path(sys.executable).resolve().parent
        dirs += [exe_dir / "bin", exe_dir, exe_dir / "_internal" / "bin", exe_dir / "_internal"]
    if include_appdir and not getattr(sys, "frozen", False):
        appdir = os.environ.get("APPDIR")
        if appdir:
            dirs += [Path(appdir) / "usr" / "bin", Path(appdir) / "bin"]
    return dirs


def find_tool(name: str, env_var: str | None = None) -> str | None:
    """Locate a bundled or system tool.

    In a frozen AppImage, only bundled tools are trusted: environment overrides
    and PATH lookup are ignored so a local attacker cannot substitute binaries.
    In development, env overrides and PATH are honored for tests/toolchains.
    """
    frozen = bool(getattr(sys, "frozen", False))
    if frozen:
        # Never use APPDIR/environment-derived directories in a frozen bundle.
        bundle_roots = [Path(getattr(sys, "_MEIPASS", "")).resolve(), Path(sys.executable).resolve().parent]
        for directory in _bundle_dirs(include_appdir=False):
            candidate = (directory / name).resolve()
            if not any(candidate.is_relative_to(root) for root in bundle_roots if str(root) != "."):
                continue
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
        return None
    if env_var:
        override = os.environ.get(env_var)
        if override:
            candidate = Path(override)
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
    for directory in _bundle_dirs():
        candidate = directory / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return shutil.which(name)


def require_tool(name: str, env_var: str | None = None) -> str:
    tool = find_tool(name, env_var)
    if not tool:
        raise ToolError(
            f"Required tool '{name}' was not found. Install FFmpeg or use the packaged AppImage."
        )
    return tool


def ffmpeg_path() -> str:
    return require_tool("ffmpeg", "TRACEWIPER_FFMPEG")


def ffprobe_path() -> str:
    return require_tool("ffprobe", "TRACEWIPER_FFPROBE")


@dataclass
class XattrAudit:
    """Tri-state filesystem xattr audit (never conflates errors with clean)."""

    status: str  # clean | present | error
    issues: list[str] = field(default_factory=list)


def filesystem_metadata_audit(path: str | Path) -> XattrAudit:
    """Report filesystem extended attributes that can identify where a file came from.

    Newly created outputs normally have none. The list covers download-origin,
    quarantine, Spotlight and other user xattrs; OS security labels are ignored.
    Inspection failures are reported as errors so verification fails closed.
    """
    try:
        attributes = os.listxattr(os.fspath(path))
    except (OSError, AttributeError) as exc:
        return XattrAudit("error", [f"Could not inspect filesystem xattrs: {exc}"])
    issues: list[str] = []
    for attribute in attributes:
        lowered = attribute.lower()
        if attribute.startswith("user.") or any(
            token in lowered
            for token in ("wherefroms", "quarantine", "zone.identifier", "xdg.origin", "kmditem", "com.apple.metadata")
        ):
            issues.append(f"Filesystem xattr remains: {attribute}")
    return XattrAudit("present" if issues else "clean", issues)


def filesystem_metadata_issues(path: str | Path) -> list[str]:
    """Compatibility wrapper returning xattr issues (including inspection errors)."""
    return filesystem_metadata_audit(path).issues


def jpegtran_path() -> str | None:
    return find_tool("jpegtran", "TRACEWIPER_JPEGTRAN")


def _signal_process_group(proc: subprocess.Popen, sig: int) -> None:
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.send_signal(sig)
        except OSError:
            pass


def _apply_child_limits(proc: subprocess.Popen, timeout: float | None) -> None:
    """Best-effort per-process resource limits for native helper processes."""
    try:
        resource.prlimit(proc.pid, resource.RLIMIT_CORE, (0, 0))
    except (OSError, ValueError, AttributeError):
        pass
    if timeout:
        cpu = max(1, int(math.ceil(timeout)) + 30)
        try:
            resource.prlimit(proc.pid, resource.RLIMIT_CPU, (cpu, cpu))
        except (OSError, ValueError, AttributeError):
            pass
    for env_name, limit_name in (
        ("TRACEWIPER_CHILD_AS_MB", "RLIMIT_AS"),
        ("TRACEWIPER_CHILD_FSIZE_MB", "RLIMIT_FSIZE"),
    ):
        raw = os.environ.get(env_name)
        if not raw:
            continue
        try:
            limit = int(float(raw) * 1024 * 1024)
            if limit > 0:
                resource.prlimit(proc.pid, getattr(resource, limit_name), (limit, limit))
        except (OSError, ValueError, AttributeError, TypeError):
            pass


def _stop_process_group(proc: subprocess.Popen, *, graceful: bool) -> None:
    if graceful:
        _signal_process_group(proc, signal.SIGTERM)
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
    _signal_process_group(proc, signal.SIGKILL)
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def run_process(
    cmd: Sequence[str],
    *,
    cancel_event: threading.Event | None = None,
    timeout: float | None = None,
) -> tuple[int, str, bool]:
    """Run a subprocess, returning ``(returncode, stderr, canceled)``.

    Helpers run in their own session/process group so timeout and cancellation
    kill the whole helper tree. The process is terminated promptly when
    ``cancel_event`` is set, or killed when the timeout expires (returncode 124).
    """
    try:
        proc = subprocess.Popen(
            list(cmd),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            start_new_session=True,
        )
    except OSError as exc:
        raise ToolError(f"Could not start '{cmd[0]}': {exc}") from exc
    _apply_child_limits(proc, timeout)

    deadline = time.monotonic() + timeout if timeout else None
    canceled = False
    timed_out = False
    stderr = ""
    while True:
        try:
            _, stderr = proc.communicate(timeout=0.1)
            break
        except subprocess.TimeoutExpired:
            if cancel_event is not None and cancel_event.is_set():
                canceled = True
                _stop_process_group(proc, graceful=True)
                try:
                    _, stderr = proc.communicate(timeout=1)
                except (subprocess.TimeoutExpired, ValueError):
                    stderr = ""
                break
            if deadline is not None and time.monotonic() > deadline:
                timed_out = True
                _stop_process_group(proc, graceful=False)
                try:
                    _, stderr = proc.communicate(timeout=1)
                except (subprocess.TimeoutExpired, ValueError):
                    stderr = ""
                break

    if canceled:
        return proc.returncode if proc.returncode is not None else -15, stderr or "", True
    if timed_out:
        return 124, (stderr or "") + "\nTimed out.", False
    return proc.returncode, stderr or "", False


def run_ffmpeg(
    args: Sequence[str],
    *,
    cancel_event: threading.Event | None = None,
    timeout: float | None = None,
) -> tuple[int, str, bool]:
    ffmpeg = ffmpeg_path()
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-y", "-loglevel", "error", *args]
    return run_process(cmd, cancel_event=cancel_event, timeout=timeout)


def run_ffprobe_json(
    path: str | Path,
    *,
    timeout: float = 60,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    ffprobe = ffprobe_path()
    # Resolve to an absolute path so a filename beginning with "-" can never be
    # interpreted as an ffprobe option.
    probe_path = Path(path).expanduser().resolve()
    cmd = [
        ffprobe,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        "-show_chapters",
        os.fspath(probe_path),
    ]
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            start_new_session=True,
        )
    except OSError as exc:
        raise ToolError(f"ffprobe failed to inspect '{path}': {exc}") from exc
    _apply_child_limits(proc, timeout)
    deadline = time.monotonic() + timeout
    canceled = False
    timed_out = False
    stdout = ""
    stderr = ""
    while True:
        try:
            stdout, stderr = proc.communicate(timeout=0.1)
            break
        except subprocess.TimeoutExpired:
            if cancel_event is not None and cancel_event.is_set():
                canceled = True
                _stop_process_group(proc, graceful=True)
                try:
                    stdout, stderr = proc.communicate(timeout=1)
                except (subprocess.TimeoutExpired, ValueError):
                    pass
                break
            if time.monotonic() > deadline:
                timed_out = True
                _stop_process_group(proc, graceful=False)
                try:
                    stdout, stderr = proc.communicate(timeout=1)
                except (subprocess.TimeoutExpired, ValueError):
                    pass
                break
    if canceled:
        raise ToolError("Cancelled.")
    if timed_out:
        raise ToolError(f"ffprobe timed out after {timeout:.0f}s while reading media file.")
    if proc.returncode != 0:
        detail = stderr.strip().splitlines()[-1] if stderr.strip() else "unknown error"
        raise ToolError(f"Could not read media file: {detail}")
    try:
        data = json.loads(stdout or "{}")
    except json.JSONDecodeError as exc:
        raise ToolError("ffprobe returned invalid JSON.") from exc
    return data
