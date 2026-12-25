"""Supported formats and small shared helpers."""

from __future__ import annotations

import atexit
import ctypes
import errno
import os
import shutil
import signal
import stat
import tempfile
import threading
import time
from pathlib import Path
from typing import BinaryIO

from .models import MediaKind

# Camera RAW formats decoded with LibRaw/rawpy and saved as clean JPEGs.
RAW_EXTENSIONS: set[str] = {
    ".dng",
    ".cr2",
    ".cr3",
    ".crw",
    ".nef",
    ".nrw",
    ".arw",
    ".srf",
    ".sr2",
    ".raf",
    ".rw2",
    ".orf",
    ".pef",
    ".srw",
    ".3fr",
    ".erf",
    ".kdc",
    ".dcr",
    ".mrw",
    ".x3f",
}

# Image formats we can clean. HEIC/HEIF needs the optional pillow-heif package.
IMAGE_EXTENSIONS: set[str] = {
    ".jpg",
    ".jpeg",
    ".jpe",
    ".jfif",
    ".png",
    ".webp",
    ".tif",
    ".tiff",
    ".bmp",
    ".gif",
    ".heic",
    ".heif",
    ".avif",
} | RAW_EXTENSIONS

# Video formats handled by FFmpeg. Cleaning keeps the original container when
# lossless remuxing works and falls back to H.264/AAC MP4 otherwise.
VIDEO_EXTENSIONS: set[str] = {
    ".mp4",
    ".m4v",
    ".mov",
    ".qt",
    ".3gp",
    ".3g2",
    ".mkv",
    ".webm",
    ".avi",
    ".flv",
    ".wmv",
    ".asf",
    ".mpg",
    ".mpeg",
    ".m2v",
    ".ts",
    ".mts",
    ".m2ts",
    ".ogv",
    ".vob",
    ".divx",
    ".f4v",
    ".mxf",
}

JPEG_EXTENSIONS = {".jpg", ".jpeg", ".jpe", ".jfif"}
MP4_FAMILY_EXTENSIONS = {".mp4", ".m4v", ".mov", ".qt", ".3gp", ".3g2"}

SUPPORTED_EXTENSIONS = IMAGE_EXTENSIONS | VIDEO_EXTENSIONS


def detect_kind(path: str | Path) -> MediaKind | None:
    ext = Path(path).suffix.lower()
    if ext in IMAGE_EXTENSIONS:
        return MediaKind.IMAGE
    if ext in VIDEO_EXTENSIONS:
        return MediaKind.VIDEO
    return None


def is_supported(path: str | Path) -> bool:
    return detect_kind(path) is not None


def friendly_size(num_bytes: int | float) -> str:
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def image_file_filter() -> str:
    exts = " ".join(f"*{e}" for e in sorted(IMAGE_EXTENSIONS))
    return f"Images ({exts})"


def video_file_filter() -> str:
    exts = " ".join(f"*{e}" for e in sorted(VIDEO_EXTENSIONS))
    return f"Videos ({exts})"


def media_file_filter() -> str:
    return f"Images and videos ({image_file_filter()[8:-1]} {video_file_filter()[8:-1]})"


def unique_output_path(dest_dir: Path, stem: str, suffix: str, out_suffix: str) -> Path:
    """Return a non-existing path like ``stem_suffix.ext`` or ``stem_suffix_2.ext``."""
    dest_dir = Path(dest_dir)
    candidate = dest_dir / f"{stem}{suffix}{out_suffix}"
    counter = 2
    while os.path.lexists(candidate):
        candidate = dest_dir / f"{stem}{suffix}_{counter}{out_suffix}"
        counter += 1
    return candidate


def _current_umask() -> int:
    """Read the process umask without mutating it (Linux /proc; fallback 022)."""
    try:
        with open("/proc/self/status", "r", encoding="ascii", errors="ignore") as handle:
            for line in handle:
                if line.startswith("Umask:"):
                    return int(line.split()[1], 8)
    except (OSError, ValueError, IndexError):
        pass
    return 0o022


_ACTIVE_WORKDIRS: set[Path] = set()
_WORKDIR_FDS: dict[Path, tuple[Path, int]] = {}
_ACTIVE_WORKDIRS_LOCK = threading.Lock()


def _close_fd(fd: int) -> None:
    try:
        os.close(fd)
    except OSError:
        pass


def _cleanup_active_workdirs() -> None:
    with _ACTIVE_WORKDIRS_LOCK:
        workdirs = list(_ACTIVE_WORKDIRS)
        fds = list(_WORKDIR_FDS.values())
        _ACTIVE_WORKDIRS.clear()
        _WORKDIR_FDS.clear()
    for _exposed, real, fd in fds:
        _close_fd(fd)
    for workdir in workdirs:
        shutil.rmtree(workdir, ignore_errors=True)


atexit.register(_cleanup_active_workdirs)


def _sigterm_handler(signum: int, _frame: object) -> None:
    _cleanup_active_workdirs()
    try:
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)
    except OSError:
        pass


try:
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, _sigterm_handler)
except (ValueError, OSError):  # pragma: no cover - non-main thread or restricted env
    pass

STALE_WORKDIR_AGE_SECONDS = 3600


def sweep_stale_workdirs(dest_dir: Path) -> None:
    """Remove old crash-leftover .tracewiper-* workdirs/stage files."""
    dest_dir = Path(dest_dir)
    try:
        entries = list(dest_dir.iterdir())
    except OSError:
        return
    with _ACTIVE_WORKDIRS_LOCK:
        active = set(_ACTIVE_WORKDIRS)
    now = time.time()
    for entry in entries:
        name = entry.name
        if not (name.startswith(".tracewiper-") or name.startswith(".tracewiper-stage-")):
            continue
        if entry in active:
            continue
        try:
            st = entry.lstat()
        except OSError:
            continue
        if now - st.st_mtime < STALE_WORKDIR_AGE_SECONDS:
            continue
        try:
            if stat.S_ISLNK(st.st_mode) or stat.S_ISREG(st.st_mode):
                entry.unlink()
            elif stat.S_ISDIR(st.st_mode):
                shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            pass


def cleanup_workdir(workdir: Path) -> None:
    """Remove a workdir and stop tracking it for atexit cleanup."""
    key = Path(workdir)
    with _ACTIVE_WORKDIRS_LOCK:
        entry = _WORKDIR_FDS.pop(key, None)
        if entry is not None:
            _exposed, _real, fd = entry
            _ACTIVE_WORKDIRS.discard(_real)
    if entry is not None:
        _exposed, real, fd = entry
        _close_fd(fd)
        shutil.rmtree(real, ignore_errors=True)
    else:
        with _ACTIVE_WORKDIRS_LOCK:
            _ACTIVE_WORKDIRS.discard(key)
        shutil.rmtree(key, ignore_errors=True)


def create_private_workdir(dest_dir: Path) -> Path:
    """Create a 0700 temporary work directory inside ``dest_dir``.

    The returned path goes through an open directory descriptor
    (``/proc/self/fd/N``) so a local attacker cannot rename the workdir entry
    in the destination directory and substitute a symlink. Group/world-writable
    destination directories without the sticky bit are refused outright.
    """
    dest_dir = Path(dest_dir)
    try:
        dest_stat = os.stat(dest_dir)
    except OSError as exc:
        raise OSError(f"Could not inspect output folder: {exc}") from exc
    if (dest_stat.st_mode & 0o022) and not (dest_stat.st_mode & stat.S_ISVTX):
        raise OSError(
            "Refusing to write to a group/world-writable output folder without a sticky bit. "
            "Choose a private output folder."
        )
    sweep_stale_workdirs(dest_dir)
    real = Path(tempfile.mkdtemp(prefix=".tracewiper-", dir=str(dest_dir)))
    try:
        os.chmod(real, 0o700)
        fd = os.open(real, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        shutil.rmtree(real, ignore_errors=True)
        raise
    exposed = Path(f"/proc/self/fd/{fd}")
    if not exposed.is_dir():
        _close_fd(fd)
        shutil.rmtree(real, ignore_errors=True)
        raise OSError("Could not anchor the private work directory via /proc/self/fd.")
    with _ACTIVE_WORKDIRS_LOCK:
        _ACTIVE_WORKDIRS.add(real)
        _WORKDIR_FDS[exposed] = (exposed, real, fd)
    return exposed


def open_temp_output(tmp_path: Path) -> BinaryIO:
    """Open an existing temp output without following symlinks."""
    fd = os.open(tmp_path, os.O_RDWR | os.O_TRUNC | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError("Temporary output is not a regular file.")
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
    except BaseException:
        _close_fd(fd)
        raise
    return os.fdopen(fd, "w+b")


def write_temp_bytes(tmp_path: Path, data: bytes) -> None:
    """Write bytes to an existing temp output without following symlinks."""
    with open_temp_output(tmp_path) as handle:
        handle.write(data)


_RENAME_NOREPLACE = 1
_AT_FDCWD = -100


def _rename_noreplace(src: Path, dest: Path) -> None:
    """Atomic no-replace rename using Linux renameat2(RENAME_NOREPLACE)."""
    libc = ctypes.CDLL(None, use_errno=True)
    renameat2 = getattr(libc, "renameat2", None)
    if renameat2 is None:
        raise OSError(errno.ENOSYS, "renameat2 is unavailable")
    renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    renameat2.restype = ctypes.c_int
    rc = renameat2(
        _AT_FDCWD,
        os.fsencode(src),
        _AT_FDCWD,
        os.fsencode(dest),
        _RENAME_NOREPLACE,
    )
    if rc != 0:
        err = ctypes.get_errno()
        if err == errno.EEXIST:
            raise FileExistsError(err, os.strerror(err), os.fspath(dest))
        raise OSError(err, os.strerror(err), os.fspath(dest))


def _published_mode(source_mode: int | None) -> int:
    umask = _current_umask()
    if source_mode is None:
        return 0o600
    mode = stat.S_IMODE(source_mode) & 0o666 & ~umask
    return mode or 0o600


def publish_output(
    tmp_path: Path,
    dest_dir: Path,
    stem: str,
    suffix: str,
    out_ext: str,
    *,
    expected_stat: os.stat_result | None = None,
    source_mode: int | None = None,
    cancel_event: threading.Event | None = None,
) -> Path:
    """Publish a verified temp file atomically under a fresh name.

    Output permissions are never more permissive than the source file or the
    process umask (falling back to 0600). Hard links provide atomic no-clobber
    publishing; filesystems without hard links stage a copy and publish with
    atomic renameat2(RENAME_NOREPLACE). Filesystems supporting neither fail
    closed instead of risk publishing a partial file.
    """
    tmp_path = Path(tmp_path)
    dest_dir = Path(dest_dir)
    src_stat = os.lstat(tmp_path)
    if not stat.S_ISREG(src_stat.st_mode):
        raise OSError("Temporary output is not a regular file.")
    if expected_stat is not None and (src_stat.st_dev, src_stat.st_ino) != (
        expected_stat.st_dev,
        expected_stat.st_ino,
    ):
        raise OSError("Temporary output was replaced before publication.")
    mode = _published_mode(source_mode)
    try:
        os.chmod(tmp_path, mode)
    except OSError:
        pass

    def verify_published(dest_path: Path) -> None:
        from .tools import filesystem_metadata_audit

        audit = filesystem_metadata_audit(dest_path)
        if audit.status != "clean":
            try:
                dest_path.unlink(missing_ok=True)
            except OSError:
                pass
            detail = "; ".join(audit.issues) if audit.issues else audit.status
            raise OSError(f"Published output failed xattr verification: {detail}")

    for _attempt in range(64):
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Cancelled.")
        dest = unique_output_path(dest_dir, stem, suffix, out_ext)
        try:
            os.link(tmp_path, dest)
        except FileExistsError:
            continue
        except OSError:
            # Filesystems without hard links: stage a private copy in the
            # destination directory and atomically publish it with renameat2.
            stage_fd, stage_name = tempfile.mkstemp(prefix=".tracewiper-stage-", dir=str(dest_dir))
            stage = Path(stage_name)
            try:
                try:
                    os.fchmod(stage_fd, mode)
                except OSError:
                    pass
                with open(tmp_path, "rb") as source, os.fdopen(stage_fd, "wb") as target:
                    shutil.copyfileobj(source, target, length=1024 * 1024)
                after = os.lstat(tmp_path)
                if (after.st_dev, after.st_ino) != (src_stat.st_dev, src_stat.st_ino):
                    raise OSError("Temporary output was replaced during publication.")
                try:
                    _rename_noreplace(stage, dest)
                except FileExistsError:
                    continue
                except OSError as exc:
                    if exc.errno in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP):
                        raise OSError(
                            "Filesystem does not support atomic no-clobber publication."
                        ) from exc
                    raise
            finally:
                stage.unlink(missing_ok=True)
            verify_published(dest)
            tmp_path.unlink(missing_ok=True)
            return dest
        # Hard link shares the verified inode, but re-audit xattrs anyway in
        # case the destination filesystem attaches default attributes.
        verify_published(dest)
        tmp_path.unlink(missing_ok=True)
        return dest
    raise OSError("Could not find a free output filename after 64 attempts.")
