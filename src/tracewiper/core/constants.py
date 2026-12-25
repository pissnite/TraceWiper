"""Supported formats and small shared helpers."""

from __future__ import annotations

import ctypes
import errno
import os
import shutil
import stat
import tempfile
from pathlib import Path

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
    while candidate.exists():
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


def create_private_workdir(dest_dir: Path) -> Path:
    """Create a 0700 temporary work directory inside ``dest_dir``.

    All intermediate files live in this private directory, which closes the
    simple mkstemp-close-then-reopen pathname race in shared destination
    directories. The caller must remove it in a finally block.
    """
    workdir = Path(tempfile.mkdtemp(prefix=".tracewiper-", dir=str(dest_dir)))
    try:
        os.chmod(workdir, 0o700)
    except OSError:
        pass
    return workdir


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


def publish_output(
    tmp_path: Path,
    dest_dir: Path,
    stem: str,
    suffix: str,
    out_ext: str,
    *,
    expected_stat: os.stat_result | None = None,
) -> Path:
    """Publish a verified temp file under a fresh, non-clobbering name.

    The temp file stays 0600 during processing/verification and only gets normal
    umask-based permissions at publish time. The source inode is validated before
    publication. Hard links provide atomic no-clobber publishing; filesystems
    without hard links stage a copy in the destination filesystem and publish it
    with atomic renameat2(RENAME_NOREPLACE). A final exclusive-create copy is used
    only if the filesystem supports neither hard links nor RENAME_NOREPLACE; that
    last-resort path is not atomic and is documented in SECURITY.md.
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
    mode = 0o666 & ~_current_umask()
    try:
        os.chmod(tmp_path, mode)
    except OSError:
        pass
    while True:
        dest = unique_output_path(dest_dir, stem, suffix, out_ext)
        try:
            os.link(tmp_path, dest)
        except FileExistsError:
            continue  # another process took the name; pick the next one
        except OSError:
            # FAT/exFAT/network filesystems may not support hard links. Stage a
            # private copy in the destination directory and atomically publish it.
            stage_fd, stage_name = tempfile.mkstemp(prefix=".tracewiper-stage-", dir=str(dest_dir))
            stage = Path(stage_name)
            try:
                with open(tmp_path, "rb") as source, os.fdopen(stage_fd, "wb") as target:
                    shutil.copyfileobj(source, target, length=1024 * 1024)
                # Detect source replacement during the copy.
                after = os.lstat(tmp_path)
                if (after.st_dev, after.st_ino) != (src_stat.st_dev, src_stat.st_ino):
                    raise OSError("Temporary output was replaced during publication.")
                os.chmod(stage, mode)
                try:
                    _rename_noreplace(stage, dest)
                except FileExistsError:
                    continue
                except OSError as exc:
                    if exc.errno not in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP):
                        raise
                    # Rare filesystems with neither hard links nor renameat2.
                    # Keep the documented, exclusive-create last resort.
                    try:
                        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
                    except FileExistsError:
                        continue
                    try:
                        with open(stage, "rb") as source, os.fdopen(fd, "wb") as target:
                            shutil.copyfileobj(source, target, length=1024 * 1024)
                    except Exception:
                        dest.unlink(missing_ok=True)
                        raise
            finally:
                stage.unlink(missing_ok=True)
            tmp_path.unlink(missing_ok=True)
            return dest
        tmp_path.unlink(missing_ok=True)
        return dest
