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
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence


class ToolError(RuntimeError):
    """Raised when a required external tool cannot be found or fails to launch."""


def env_value(name: str, default: str | None = None) -> str | None:
    """Read a tuning environment variable; ignored in frozen builds for consistency."""
    if getattr(sys, "frozen", False):
        return default
    return os.environ.get(name, default)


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
        meipass = getattr(sys, "_MEIPASS", None)
        if not meipass or not Path(meipass).is_dir():
            return None
        bundle_roots = [Path(meipass).resolve(), Path(sys.executable).resolve().parent]
        for directory in _bundle_dirs(include_appdir=False):
            candidate = (directory / name).resolve()
            if not any(candidate.is_relative_to(root) for root in bundle_roots):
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
    if proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, 0)
    except (ProcessLookupError, PermissionError, OSError):
        return
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _env_mb(name: str, default_mb: int, *, min_mb: int = 64, max_mb: int = 65536) -> int:
    raw = env_value(name)
    if raw is None:
        return default_mb
    try:
        value = int(float(raw))
    except (ValueError, TypeError):
        return default_mb
    if not (min_mb <= value <= max_mb):
        return default_mb
    return value


def _child_env() -> dict[str, str]:
    """Minimal helper environment: drops LD_PRELOAD, FFREPORT, PYTHONPATH, etc."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
        "LANG": "C",
        "LC_ALL": "C",
    }
    ld_path = os.environ.get("LD_LIBRARY_PATH")
    if ld_path:
        env["LD_LIBRARY_PATH"] = ld_path
    return env


def _apply_child_limits(proc: subprocess.Popen, timeout: float | None) -> None:
    """Best-effort per-process resource limits for native helper processes."""
    try:
        resource.prlimit(proc.pid, resource.RLIMIT_CORE, (0, 0))
    except (OSError, ValueError, AttributeError):
        pass
    if timeout:
        cpu = max(1, int(math.ceil(min(timeout, 6 * 3600))) + 30)
        try:
            resource.prlimit(proc.pid, resource.RLIMIT_CPU, (cpu, cpu))
        except (OSError, ValueError, AttributeError):
            pass
    for env_name, limit_name, default_mb, min_mb, max_mb in (
        ("TRACEWIPER_CHILD_AS_MB", "RLIMIT_AS", 8192, 256, 65536),
        ("TRACEWIPER_CHILD_FSIZE_MB", "RLIMIT_FSIZE", 32768, 64, 65536),
    ):
        limit = _env_mb(env_name, default_mb, min_mb=min_mb, max_mb=max_mb) * 1024 * 1024
        try:
            resource.prlimit(proc.pid, getattr(resource, limit_name), (limit, limit))
        except (OSError, ValueError, AttributeError, TypeError):
            pass


def _stop_process_group(proc: subprocess.Popen, *, graceful: bool) -> None:
    if graceful and proc.returncode is None:
        _signal_process_group(proc, signal.SIGTERM)
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
    if proc.returncode is None:
        _signal_process_group(proc, signal.SIGKILL)
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def _read_tail(file_obj, limit: int = 65536) -> str:
    try:
        file_obj.flush()
    except Exception:
        pass
    try:
        file_obj.seek(0, os.SEEK_END)
        size = file_obj.tell()
        file_obj.seek(max(0, size - limit))
        return file_obj.read().decode("utf-8", "replace")
    except Exception:
        return ""


def run_process(
    cmd: Sequence[str],
    *,
    cancel_event: threading.Event | None = None,
    timeout: float | None = None,
    stdin_path: Path | None = None,
    stdout_path: Path | None = None,
    pass_fds: tuple[int, ...] = (),
) -> tuple[int, str, bool]:
    """Run a subprocess, returning ``(returncode, stderr, canceled)``.

    Helpers run in their own session/process group with rlimits and a minimal
    environment. Stderr is capped to its last 64 KiB via a temporary file.
    File paths are opened with O_NOFOLLOW so a planted symlink is never followed.
    """
    stdin_handle = None
    stdout_handle = None
    stderr_file = tempfile.TemporaryFile()
    try:
        if stdin_path is not None:
            fd_in = os.open(stdin_path, os.O_RDONLY | os.O_NOFOLLOW)
            stdin_handle = os.fdopen(fd_in, "rb")
        if stdout_path is not None:
            fd_out = os.open(
                stdout_path,
                os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW,
                0o600,
            )
            stdout_handle = os.fdopen(fd_out, "wb")
        try:
            proc = subprocess.Popen(
                list(cmd),
                stdin=stdin_handle if stdin_handle is not None else subprocess.DEVNULL,
                stdout=stdout_handle if stdout_handle is not None else subprocess.DEVNULL,
                stderr=stderr_file,
                start_new_session=True,
                env=_child_env(),
                pass_fds=pass_fds,
            )
        except OSError as exc:
            raise ToolError(f"Could not start '{cmd[0]}': {exc}") from exc
        _apply_child_limits(proc, timeout)

        deadline = time.monotonic() + timeout if timeout else None
        canceled = False
        timed_out = False
        while True:
            try:
                proc.wait(timeout=0.1)
                break
            except subprocess.TimeoutExpired:
                if cancel_event is not None and cancel_event.is_set():
                    canceled = True
                    _stop_process_group(proc, graceful=True)
                    break
                if deadline is not None and time.monotonic() > deadline:
                    timed_out = True
                    _stop_process_group(proc, graceful=False)
                    break
        stderr = _read_tail(stderr_file)
        returncode = proc.returncode if proc.returncode is not None else -1
        if canceled:
            return returncode if returncode not in (0, -1) else -15, stderr, True
        if timed_out:
            return 124, stderr + "\nTimed out.", False
        return returncode, stderr, False
    finally:
        for handle in (stdin_handle, stdout_handle, stderr_file):
            if handle is not None:
                try:
                    handle.close()
                except OSError:
                    pass


_MP4_FAMILY_SUFFIXES = {".mp4", ".m4v", ".mov", ".qt", ".3gp", ".3g2", ".f4v"}


def file_input_options(path: str | Path) -> list[str]:
    """Input-specific hardening options (mov-only options must not be global)."""
    if Path(path).suffix.lower() in _MP4_FAMILY_SUFFIXES:
        return ["-enable_drefs", "0"]
    return []


DEFAULT_PROTOCOL_WHITELIST = "file,crypto,data"


def run_ffmpeg(
    args: Sequence[str],
    *,
    cancel_event: threading.Event | None = None,
    timeout: float | None = None,
    protocol_whitelist: str = DEFAULT_PROTOCOL_WHITELIST,
    pass_fds: tuple[int, ...] = (),
) -> tuple[int, str, bool]:
    ffmpeg = ffmpeg_path()
    extra: list[str] = []
    if "-i" in args:
        idx = list(args).index("-i")
        if idx + 1 < len(args):
            extra = file_input_options(args[idx + 1])
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-y",
        "-loglevel",
        "error",
        "-max_alloc",
        "268435456",
        "-protocol_whitelist",
        protocol_whitelist,
        *extra,
        *args,
    ]
    return run_process(
        cmd,
        cancel_event=cancel_event,
        timeout=timeout,
        pass_fds=pass_fds,
    )


def run_ffprobe_json(
    path: str | Path,
    *,
    timeout: float = 60,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    ffprobe = ffprobe_path()
    # Resolve to an absolute path so a filename beginning with "-" can never be
    # interpreted as an ffprobe option or protocol URL.
    probe_path = Path(path).expanduser().resolve()
    cmd = [
        ffprobe,
        "-v",
        "error",
        "-protocol_whitelist",
        "file",
        *file_input_options(probe_path),
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        "-show_chapters",
        os.fspath(probe_path),
    ]
    stdout_file = tempfile.TemporaryFile()
    stderr_file = tempfile.TemporaryFile()
    try:
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=stdout_file,
                stderr=stderr_file,
                start_new_session=True,
                env=_child_env(),
            )
        except OSError as exc:
            raise ToolError(f"ffprobe failed to inspect '{path}': {exc}") from exc
        _apply_child_limits(proc, timeout)
        deadline = time.monotonic() + timeout
        canceled = False
        timed_out = False
        while True:
            try:
                proc.wait(timeout=0.1)
                break
            except subprocess.TimeoutExpired:
                if cancel_event is not None and cancel_event.is_set():
                    canceled = True
                    _stop_process_group(proc, graceful=True)
                    break
                if time.monotonic() > deadline:
                    timed_out = True
                    _stop_process_group(proc, graceful=False)
                    break
        stderr = _read_tail(stderr_file)
        if canceled:
            raise ToolError("Cancelled.")
        if timed_out:
            raise ToolError(f"ffprobe timed out after {timeout:.0f}s while reading media file.")
        if proc.returncode != 0:
            detail = stderr.strip().splitlines()[-1] if stderr.strip() else "unknown error"
            raise ToolError(f"Could not read media file: {detail}")
        stdout_file.seek(0, os.SEEK_END)
        if stdout_file.tell() > 16 * 1024 * 1024:
            raise ToolError("ffprobe output is too large to inspect safely.")
        stdout_file.seek(0)
        stdout = stdout_file.read(16 * 1024 * 1024).decode("utf-8", "replace")
        try:
            data = json.loads(stdout or "{}")
        except json.JSONDecodeError as exc:
            raise ToolError("ffprobe returned invalid JSON.") from exc
        return data
    finally:
        for handle in (stdout_file, stderr_file):
            try:
                handle.close()
            except OSError:
                pass
