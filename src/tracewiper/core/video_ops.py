"""Video metadata inspection, cleaning, smart MP4 conversion, and verification."""

from __future__ import annotations

import os
import select
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from .constants import MP4_FAMILY_EXTENSIONS, create_private_workdir, publish_output
from .models import Action, MediaKind, ProcessResult, VerificationReport
from .tools import (
    ToolError,
    ffmpeg_path,
    filesystem_metadata_audit,
    run_ffmpeg,
    run_ffprobe_json,
)

# Codecs that can be copied into an MP4 container without re-encoding.
# Only H.264/HEVC video are safe: their SEI is audited and stripped. AV1/MPEG-4
# Visual can carry metadata OBUs/user data that a remux cannot verify, so
# smart conversion transcodes them instead. No audio codec is structurally
# audited for in-band metadata (AAC fill elements, AC-3 addbsi, E-AC-3 EMDF),
# so video cleaning/conversion always re-encodes audio to fresh AAC.
MP4_SAFE_VIDEO = {"h264", "hevc"}
MP4_SAFE_AUDIO: set[str] = set()
HDR_TRANSFERS = {"smpte2084", "arib-std-b67"}

ALLOWED_FORMAT_TAGS = {"major_brand", "minor_version", "compatible_brands"}
GENERIC_HANDLER_NAMES = {
    "videohandler",
    "soundhandler",
    "core media video",
    "core media audio",
    "iso media file produced by google inc.",
    "video handler",
    "sound handler",
}
GENERIC_STREAM_ENCODERS = {"h.264", "hevc", "h265", "aac", "mp3", "ac3", "eac3", "vp8", "vp9", "opus", "vorbis", "av1"}


class VideoCleanError(RuntimeError):
    """A user-presentable video processing error."""


# ---------------------------------------------------------------------------
# Probe helpers
# ---------------------------------------------------------------------------


def _primary_video_stream(probe: dict[str, Any]) -> dict[str, Any] | None:
    for stream in probe.get("streams", []):
        if stream.get("codec_type") == "video" and not stream.get("disposition", {}).get("attached_pic"):
            return stream
    return None


def _attached_pics(probe: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        s
        for s in probe.get("streams", [])
        if s.get("codec_type") == "video" and s.get("disposition", {}).get("attached_pic")
    ]


def _audio_streams(probe: dict[str, Any]) -> list[dict[str, Any]]:
    return [s for s in probe.get("streams", []) if s.get("codec_type") == "audio"]


def _other_streams(probe: dict[str, Any]) -> list[dict[str, Any]]:
    return [s for s in probe.get("streams", []) if s.get("codec_type") not in ("video", "audio")]


def _friendly_tag_name(key: str) -> str:
    k = key.lower()
    if "location" in k or "gps" in k:
        return "GPS location"
    if "creation" in k or "date" in k or "timecode" in k:
        return "Creation time"
    if "make" in k or "model" in k or "camera" in k or "lens" in k:
        return "Camera make/model"
    if any(token in k for token in ("serial", "owner", "device", "hardware", "uuid", "identifier")):
        return "Device/camera identifiers"
    if any(token in k for token in ("screen", "display", "resolution")):
        return "Device/display info"
    if any(token in k for token in ("software", "firmware", "host", "computer")) or k.startswith("com.android"):
        return "Software/device info"
    if "encoder" in k or "writing" in k or "handler" in k or "vendor" in k:
        return "Encoder/software tags"
    if k in {
        "title",
        "artist",
        "author",
        "comment",
        "description",
        "copyright",
        "album",
        "album_artist",
        "genre",
        "composer",
        "lyrics",
        "synopsis",
    }:
        return "Title/author/comment tags"
    if k.startswith("com.apple.quicktime"):
        return "Apple QuickTime metadata"
    if "xmp" in k:
        return "XMP"
    return "Other container/stream tags"


def _inspect_from_probe(probe: dict[str, Any]) -> list[str]:
    names: list[str] = []

    def add(label: str) -> None:
        if label not in names:
            names.append(label)

    fmt = probe.get("format", {})
    format_name = str(fmt.get("format_name", ""))
    for key, value in (fmt.get("tags") or {}).items():
        if key.lower() in ALLOWED_FORMAT_TAGS:
            continue
        add(_friendly_tag_name(key))

    for stream in probe.get("streams", []):
        for key, value in (stream.get("tags") or {}).items():
            k = key.lower()
            if k == "language":
                continue
            if k == "vendor_id" and str(value).strip() in {"[0][0][0][0]", "FFMP"}:
                continue
            if k == "handler_name":
                if str(value).strip().lower() in GENERIC_HANDLER_NAMES:
                    continue
                add("Stream handler tags")
                continue
            if k == "encoder" and str(value).strip().lower() in GENERIC_STREAM_ENCODERS:
                continue
            add(_friendly_tag_name(key))

    if probe.get("chapters"):
        add("Chapters")
    if _attached_pics(probe):
        add("Embedded cover art")
    for stream in _other_streams(probe):
        ctype = stream.get("codec_type")
        if ctype == "data":
            add("Data/timecode tracks")
        elif ctype == "subtitle":
            add("Subtitle tracks")
        elif ctype == "attachment":
            add("Attachments")
        else:
            add(f"Extra {ctype} tracks")
    return names


def inspect_video_metadata(path: str | Path) -> list[str]:
    return _inspect_from_probe(run_ffprobe_json(path))


# ---------------------------------------------------------------------------
# Stream-level SEI verification
# ---------------------------------------------------------------------------


def _kill_group(proc: subprocess.Popen) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=1)
            return
        except subprocess.TimeoutExpired:
            continue


def _scan_annexb_stream(
    cmd: list[str],
    codec: str,
    timeout: float = 300.0,
    cancel_event: threading.Event | None = None,
) -> bool | None:
    """Return True if SEI NAL units are present, False if none, None on failure.

    Uses C-level bytes.find() over chunks instead of a per-byte Python loop.
    """
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        return None
    start_code = b"\x00\x00\x01"
    tail = b""
    deadline = time.monotonic() + timeout
    try:
        assert proc.stdout is not None
        fd = proc.stdout.fileno()
        while True:
            if cancel_event is not None and cancel_event.is_set():
                _kill_group(proc)
                return None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _kill_group(proc)
                return None
            ready, _, _ = select.select([fd], [], [], min(0.2, remaining))
            if not ready:
                if proc.poll() is not None:
                    break
                continue
            chunk = os.read(fd, 262144)
            if not chunk:
                break
            buf = tail + chunk
            pos = 0
            found = False
            while True:
                idx = buf.find(start_code, pos)
                if idx < 0:
                    tail = buf[-3:] if len(buf) >= 3 else buf
                    break
                header_idx = idx + 3
                if header_idx >= len(buf):
                    tail = buf[idx:]
                    break
                byte = buf[header_idx]
                if codec == "h264":
                    is_sei = (byte & 0x1F) == 6
                else:
                    is_sei = ((byte >> 1) & 0x3F) in (39, 40)
                if is_sei:
                    found = True
                    break
                pos = header_idx + 1
            if found:
                _kill_group(proc)
                return True
        remaining = max(0.1, deadline - time.monotonic())
        try:
            proc.communicate(timeout=remaining)
        except subprocess.TimeoutExpired:
            _kill_group(proc)
            return None
    except Exception:
        _kill_group(proc)
        return None
    if proc.returncode != 0:
        return None
    return False


def stream_has_sei(
    path: str | Path,
    codec: str,
    *,
    cancel_event: threading.Event | None = None,
) -> bool | None:
    """Check H.264/HEVC bitstreams for SEI NAL units (which can hold encoder data)."""
    if codec not in ("h264", "hevc"):
        return None
    try:
        ffmpeg = ffmpeg_path()
    except ToolError:
        return None
    base = [
        ffmpeg,
        "-v",
        "error",
        "-nostdin",
        "-i",
        os.fspath(path),
        "-map",
        "0:v:0",
        "-c",
        "copy",
    ]
    attempts = [
        [*base, "-bsf:v", f"{codec}_mp4toannexb", "-f", codec, "pipe:1"],
        [*base, "-f", codec, "pipe:1"],
    ]
    for cmd in attempts:
        if cancel_event is not None and cancel_event.is_set():
            return None
        result = _scan_annexb_stream(cmd, codec, cancel_event=cancel_event)
        if result is not None:
            return result
    return None


def _box_size_type(header: bytes) -> tuple[int, bytes, int] | None:
    if len(header) < 8:
        return None
    size = int.from_bytes(header[0:4], "big")
    typ = header[4:8]
    length = 8
    if size == 1:
        if len(header) < 16:
            return None
        size = int.from_bytes(header[8:16], "big")
        length = 16
    elif size == 0:
        size = -1
    return size, typ, length


_MP4_CONTAINERS = {
    b"moov",
    b"trak",
    b"mdia",
    b"minf",
    b"stbl",
    b"edts",
    b"dinf",
    b"mvex",
    b"moof",
    b"traf",
    b"mfra",
}
_MP4_STRUCTURAL_CHILDREN = {
    b"mvhd", b"tkhd", b"mdhd", b"hdlr", b"vmhd", b"smhd", b"nmhd", b"gmhd",
    b"gmin", b"text", b"tmcd", b"dref", b"url ", b"urn ", b"stsd", b"stts",
    b"ctts", b"cslg", b"stsc", b"stsz", b"stz2", b"stco", b"co64", b"stss",
    b"stsh", b"padb", b"sdtp", b"sbgp", b"sgpd", b"subs", b"saiz", b"saio",
    b"stps", b"elst", b"mehd", b"trex", b"trep", b"mfhd", b"tfhd", b"tfdt",
    b"trun", b"senc", b"tfra", b"mfro", b"tref", b"iods", b"ctab", b"clef",
    b"prof", b"enof", b"load", b"imap", b"wide",
}
_MP4_TOP_LEVEL_STRUCTURAL = {
    b"ftyp",
    b"mdat",
    b"sidx",
    b"styp",
}
_MP4_TOP_LEVEL_BOXES = (
    _MP4_TOP_LEVEL_STRUCTURAL
    | _MP4_CONTAINERS
    | {b"free", b"skip", b"wide", b"meta", b"udta"}
)


def _read_box_payload(
    handle,
    offset: int,
    length: int,
    label: str,
    issues: list[str],
    *,
    limit: int = 256 * 1024 * 1024,
) -> bytes | None:
    if length > limit:
        issues.append(f"MP4 {label} box exceeds audit size limit ({length} bytes).")
        return None
    handle.seek(offset)
    payload = handle.read(length)
    if len(payload) != length:
        issues.append(f"Truncated MP4 {label} box payload.")
        return None
    return payload


def _audit_mp4_meta(data: bytes, start: int, end: int, path: str, issues: list[str]) -> None:
    """Audit a FullBox ``meta``: only hdlr plus an empty ilst/free shell is allowed."""
    if end - start < 4:
        issues.append(f"Malformed MP4 meta box: {path}")
        return
    pos = start + 4  # skip version/flags
    while pos < end:
        if end - pos < 8:
            issues.append(f"Malformed/truncated MP4 meta child box: {path}")
            return
        parsed = _box_size_type(data[pos : pos + 16])
        if parsed is None:
            issues.append(f"Malformed MP4 meta box at {path}")
            return
        size, typ, header = parsed
        if size == -1:
            size = end - pos
        if size < header or pos + size > end:
            issues.append(f"Malformed/truncated MP4 meta box: {path}")
            return
        here = f"{path}/{typ.decode('latin1', 'replace')}"
        if typ == b"hdlr":
            pass
        elif typ in (b"free", b"skip"):
            if size > header:
                issues.append(f"Non-empty MP4 padding box: {here}")
        elif typ == b"ilst":
            if size > header:
                issues.append(f"Non-empty MP4 metadata list: {here}")
        else:
            issues.append(f"Unexpected MP4 meta box: {here}")
        pos += size


def _audit_mp4_udta(data: bytes, start: int, end: int, path: str, issues: list[str]) -> None:
    """Audit QuickTime ``udta``: allow only an empty meta shell or free padding."""
    pos = start
    while pos < end:
        if end - pos < 8:
            issues.append(f"Malformed/truncated QuickTime udta child box: {path}")
            return
        parsed = _box_size_type(data[pos : pos + 16])
        if parsed is None:
            issues.append(f"Malformed QuickTime udta box at {path}")
            return
        size, typ, header = parsed
        if size == -1:
            size = end - pos
        if size < header or pos + size > end:
            issues.append(f"Malformed/truncated QuickTime udta box: {path}")
            return
        here = f"{path}/{typ.decode('latin1', 'replace')}"
        if typ == b"meta":
            _audit_mp4_meta(data, pos + header, pos + size, here, issues)
        elif typ in (b"free", b"skip"):
            if size > header:
                issues.append(f"Non-empty QuickTime padding box: {here}")
        else:
            issues.append(f"QuickTime udta metadata box: {here}")
        pos += size


def _audit_mp4_tree(data: bytes, start: int, end: int, path: str, issues: list[str]) -> None:
    pos = start
    while pos < end:
        if end - pos < 8:
            issues.append(f"Malformed/truncated MP4 child box in {path}")
            return
        parsed = _box_size_type(data[pos : pos + 16])
        if parsed is None:
            issues.append(f"Malformed MP4 box in {path}")
            return
        size, typ, header = parsed
        if size == -1:
            size = end - pos
        if size < header or pos + size > end:
            issues.append(f"Malformed/truncated MP4 box in {path}")
            return
        here = f"{path}/{typ.decode('latin1', 'replace')}"
        payload_start = pos + header
        payload_end = pos + size
        if typ == b"ilst":
            if size > header:
                issues.append(f"Non-empty MP4 metadata list: {here}")
        elif typ == b"keys":
            issues.append(f"MP4 metadata keys box: {here}")
        elif typ == b"uuid":
            issues.append(f"MP4 uuid box: {here}")
        elif typ in (b"XMP_", b"XMP "):
            issues.append(f"XMP box: {here}")
        elif typ in (b"free", b"skip"):
            if size > header:
                issues.append(f"Non-empty MP4 padding box: {here}")
        elif typ[:1] == b"\xa9":
            issues.append(f"QuickTime metadata atom: {here}")
        elif typ == b"meta":
            _audit_mp4_meta(data, payload_start, payload_end, here, issues)
        elif typ == b"udta":
            _audit_mp4_udta(data, payload_start, payload_end, here, issues)
        elif typ in _MP4_CONTAINERS:
            _audit_mp4_tree(data, payload_start, payload_end, here, issues)
        elif typ in _MP4_STRUCTURAL_CHILDREN:
            pass
        else:
            issues.append(f"Unexpected MP4 child box: {here}")
        pos += size


def _mp4_metadata_box_issues(path: Path) -> list[str]:
    """Audit ISO-BMFF boxes directly, beyond what ffprobe exposes.

    This audit fails closed: malformed/truncated boxes, unreadable data,
    size-limited skipped sections and unknown top-level/child boxes are all
    reported as issues. FFmpeg's MP4 muxer leaves an empty
    ``udta/meta/hdlr + empty ilst`` shell; that shell contains no entries and
    is allowed. Top-level ``moof`` fragments are parsed and audited recursively.
    """
    issues: list[str] = []
    try:
        file_size = path.stat().st_size
        if file_size < 8:
            return ["Malformed MP4: file is too small to contain boxes."]
        with open(path, "rb") as handle:
            pos = 0
            saw_moov = False
            saw_media = False
            while pos < file_size:
                if file_size - pos < 8:
                    issues.append("Malformed MP4: truncated top-level box header.")
                    break
                handle.seek(pos)
                header = handle.read(16)
                parsed = _box_size_type(header)
                if parsed is None:
                    issues.append("Malformed MP4: invalid top-level box header.")
                    break
                size, typ, length = parsed
                if size == -1:
                    size = file_size - pos
                if size < length or pos + size > file_size:
                    issues.append(
                        f"Malformed/truncated top-level MP4 box: {typ.decode('latin1', 'replace')}"
                    )
                    break
                payload_len = size - length
                label = typ.decode("latin1", "replace")
                if typ == b"moov":
                    saw_moov = True
                    payload = _read_box_payload(
                        handle, pos + length, payload_len, "moov", issues, limit=256 * 1024 * 1024
                    )
                    if payload is not None:
                        _audit_mp4_tree(payload, 0, len(payload), "moov", issues)
                elif typ == b"moof":
                    saw_media = True
                    payload = _read_box_payload(
                        handle, pos + length, payload_len, "moof", issues, limit=256 * 1024 * 1024
                    )
                    if payload is not None:
                        _audit_mp4_tree(payload, 0, len(payload), "moof", issues)
                elif typ == b"mfra":
                    payload = _read_box_payload(
                        handle, pos + length, payload_len, "mfra", issues, limit=64 * 1024 * 1024
                    )
                    if payload is not None:
                        _audit_mp4_tree(payload, 0, len(payload), "mfra", issues)
                elif typ == b"mdat":
                    saw_media = True
                elif typ == b"udta":
                    payload = _read_box_payload(
                        handle, pos + length, payload_len, "udta", issues, limit=64 * 1024 * 1024
                    )
                    if payload is not None:
                        _audit_mp4_udta(payload, 0, len(payload), "udta", issues)
                elif typ == b"meta":
                    payload = _read_box_payload(
                        handle, pos + length, payload_len, "meta", issues, limit=64 * 1024 * 1024
                    )
                    if payload is not None:
                        _audit_mp4_meta(payload, 0, len(payload), "meta", issues)
                elif typ in (b"uuid", b"XMP_", b"XMP "):
                    issues.append(f"Top-level MP4 metadata box: {label}")
                elif typ in (b"free", b"skip", b"wide"):
                    if payload_len > 0:
                        issues.append(f"Non-empty top-level MP4 padding box: {label}")
                elif typ in _MP4_TOP_LEVEL_BOXES:
                    pass
                else:
                    issues.append(f"Unexpected top-level MP4 box: {label}")
                pos += size
            if not saw_moov:
                issues.append("MP4 has no moov box.")
            if not saw_media:
                issues.append("MP4 has no media data box.")
    except OSError as exc:
        issues.append(f"Could not read/audit MP4 boxes: {exc}")
    return issues


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------


def verify_video(
    path: str | Path,
    *,
    cancel_event: threading.Event | None = None,
) -> VerificationReport:
    """Independently audit a cleaned video for residual container/stream metadata."""
    path = Path(path)
    issues: list[str] = []
    checks: dict[str, Any] = {}
    stream_check = "not_checked"
    try:
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Cancelled.")
        probe = run_ffprobe_json(path, cancel_event=cancel_event)
        fmt = probe.get("format", {})
        format_name = str(fmt.get("format_name", ""))
        format_tags = fmt.get("tags") or {}
        bad_format_tags = [
            key
            for key, value in format_tags.items()
            if key.lower() not in ALLOWED_FORMAT_TAGS
        ]
        if bad_format_tags:
            issues.append("Container tags remain: " + ", ".join(sorted(bad_format_tags)))
        checks["container_tags_removed"] = not bad_format_tags

        bad_stream_tags: list[str] = []
        for index, stream in enumerate(probe.get("streams", [])):
            for key, value in (stream.get("tags") or {}).items():
                k = key.lower()
                if k == "language":
                    # Retained display/accessibility field; documented in the policy.
                    continue
                if k == "vendor_id" and str(value).strip() in {"[0][0][0][0]", "FFMP"}:
                    continue
                if k == "handler_name" and str(value).strip().lower() in GENERIC_HANDLER_NAMES:
                    continue
                bad_stream_tags.append(f"stream {index}: {key}")
        if bad_stream_tags:
            issues.append("Stream tags remain: " + ", ".join(sorted(set(bad_stream_tags))))
        checks["stream_tags_removed"] = not bad_stream_tags

        chapters = probe.get("chapters") or []
        if chapters:
            issues.append(f"{len(chapters)} chapter(s) remain")
        checks["chapters_removed"] = not chapters

        streams = probe.get("streams", [])
        video_streams = [s for s in streams if s.get("codec_type") == "video"]
        attached = _attached_pics(probe)
        extras = _other_streams(probe)
        if attached:
            issues.append("Embedded cover art remains")
        if extras:
            issues.append("Extra data/subtitle/attachment streams remain: " + ", ".join(
                sorted({str(s.get("codec_type")) for s in extras})
            ))
        primary = _primary_video_stream(probe)
        if primary is None:
            issues.append("No primary video stream found")
        if len(video_streams) - len(attached) > 1:
            issues.append("Multiple video streams remain")
        checks["only_primary_video_and_audio"] = not attached and not extras and primary is not None

        vcodec = str((primary or {}).get("codec_name", ""))
        checks["video_codec"] = vcodec
        audio_codecs = [str(s.get("codec_name", "")) for s in _audio_streams(probe)]
        checks["audio_codecs"] = audio_codecs
        bad_audio = [codec for codec in audio_codecs if codec != "aac"]
        if bad_audio:
            issues.append(
                "Audio codec(s) cannot be verified for in-band metadata and were not "
                f"re-encoded to AAC: {', '.join(sorted(set(bad_audio)))}"
            )
        checks["audio_reencoded_to_aac"] = not bad_audio
        if vcodec in ("h264", "hevc"):
            sei = stream_has_sei(path, vcodec, cancel_event=cancel_event)
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("Cancelled.")
            if sei is True:
                stream_check = "sei_present"
                issues.append(f"{vcodec.upper()} stream-level SEI metadata remains")
            elif sei is False:
                stream_check = "sei_free"
            else:
                stream_check = "error"
                issues.append(f"Could not verify {vcodec.upper()} stream-level SEI absence")
        else:
            stream_check = "not_applicable"

        if any(tag in format_name for tag in ("mp4", "mov", "m4a", "3gp", "3g2", "mj2")):
            box_issues = _mp4_metadata_box_issues(path)
            checks["mp4_metadata_boxes_clean"] = not box_issues
            issues.extend(box_issues)

        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Cancelled.")
        xattr_audit = filesystem_metadata_audit(path)
        checks["xattrs_clean"] = {
            "clean": True,
            "present": False,
            "error": "inconclusive",
        }.get(xattr_audit.status, "inconclusive")
        issues.extend(xattr_audit.issues)
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Cancelled.")
    except InterruptedError:
        issues.append("Cancelled.")
    except Exception as exc:
        issues.append(f"Could not verify file: {exc}")

    return VerificationReport(verified=not issues, issues=issues, checks=checks, stream_check=stream_check)


# ---------------------------------------------------------------------------
# FFmpeg command builders
# ---------------------------------------------------------------------------


def _color_args(vstream: dict[str, Any]) -> list[str]:
    args: list[str] = []
    for key, option in (
        ("color_primaries", "-color_primaries"),
        ("color_transfer", "-color_trc"),
        ("color_space", "-colorspace"),
    ):
        value = vstream.get(key)
        if value and value not in ("unknown", "reserved"):
            args += [option, str(value)]
    color_range = vstream.get("color_range")
    if color_range in ("tv", "pc"):
        args += ["-color_range", color_range]
    return args


def _is_hdr(vstream: dict[str, Any]) -> bool:
    return str(vstream.get("color_transfer", "")) in HDR_TRANSFERS


def _deep_transcode_args(
    source: Path,
    tmp_out: Path,
    probe: dict[str, Any],
    *,
    out_ext: str = ".mp4",
) -> list[str]:
    vstream = _primary_video_stream(probe)
    if vstream is None:
        raise VideoCleanError("No video stream found.")
    hdr = _is_hdr(vstream)
    pixel_format = "yuv420p10le" if hdr else "yuv420p"
    audio = _audio_streams(probe)
    args: list[str] = [
        "-i",
        os.fspath(source),
        "-map",
        "0:V:0?",
        "-map",
        "0:a?",
        "-map_metadata",
        "-1",
        "-map_chapters",
        "-1",
        "-sn",
        "-dn",
        "-metadata:s:v:0",
        "encoder=",
        "-c:v",
        "libx264",
        "-preset",
        "medium",
        "-crf",
        "20",
        "-pix_fmt",
        pixel_format,
        "-flags:v",
        "+bitexact",
        "-fps_mode",
        "vfr",
        *_color_args(vstream),
        "-bsf:v",
        "filter_units=remove_types=6",
    ]
    if audio:
        for index in range(len(audio)):
            args += [f"-metadata:s:a:{index}", "encoder="]
        args += ["-c:a", "aac", "-b:a", "192k", "-flags:a", "+bitexact"]
    else:
        args += ["-an"]
    args += [
        "-fflags",
        "+bitexact",
        "-max_muxing_queue_size",
        "4096",
    ]
    if out_ext in MP4_FAMILY_EXTENSIONS:
        args += ["-movflags", "+faststart"]
    args += [os.fspath(tmp_out)]
    return args


def _stream_copy_video_args(vcodec: str) -> list[str]:
    if vcodec == "h264":
        return ["-c:v", "copy", "-bsf:v", "filter_units=remove_types=6"]
    if vcodec == "hevc":
        return ["-c:v", "copy", "-bsf:v", "filter_units=remove_types=39|40"]
    return ["-c:v", "copy"]


def _remux_args(source: Path, tmp_out: Path, probe: dict[str, Any], out_ext: str) -> list[str]:
    vstream = _primary_video_stream(probe)
    if vstream is None:
        raise VideoCleanError("No video stream found.")
    vcodec = str(vstream.get("codec_name", ""))
    audio = _audio_streams(probe)
    args: list[str] = [
        "-i",
        os.fspath(source),
        "-map",
        "0:V:0?",
        "-map",
        "0:a?",
        "-map_metadata",
        "-1",
        "-map_chapters",
        "-1",
        "-sn",
        "-dn",
        *_stream_copy_video_args(vcodec),
    ]
    if audio:
        for index in range(len(audio)):
            args += [f"-metadata:s:a:{index}", "encoder="]
        # Audio bitstreams are never copied: in-band AAC/AC-3/E-AC-3 metadata
        # cannot be structurally audited, so always encode fresh AAC.
        args += ["-c:a", "aac", "-b:a", "192k", "-flags:a", "+bitexact"]
    else:
        args += ["-an"]
    args += [
        "-fflags",
        "+bitexact",
        "-max_muxing_queue_size",
        "4096",
    ]
    if out_ext in MP4_FAMILY_EXTENSIONS:
        args += ["-movflags", "+faststart"]
    args += [os.fspath(tmp_out)]
    return args


def _smart_convert_args(source: Path, tmp_out: Path, probe: dict[str, Any]) -> tuple[list[str], str]:
    vstream = _primary_video_stream(probe)
    if vstream is None:
        raise VideoCleanError("No video stream found.")
    vcodec = str(vstream.get("codec_name", ""))
    audio = _audio_streams(probe)
    audio_codecs = [str(s.get("codec_name", "")) for s in audio]
    video_copy = vcodec in MP4_SAFE_VIDEO
    audio_copy = all(codec in MP4_SAFE_AUDIO for codec in audio_codecs)

    if video_copy and audio_copy:
        args = [
            "-i",
            os.fspath(source),
            "-map",
            "0:V:0?",
            "-map",
            "0:a?",
            "-map_metadata",
            "-1",
            "-map_chapters",
            "-1",
            "-sn",
            "-dn",
            *_stream_copy_video_args(vcodec),
            "-c:a",
            "copy",
            "-fflags",
            "+bitexact",
            "-movflags",
            "+faststart",
            "-max_muxing_queue_size",
            "4096",
            os.fspath(tmp_out),
        ]
        return args, "remux"

    if video_copy:
        args = [
            "-i",
            os.fspath(source),
            "-map",
            "0:V:0?",
            "-map",
            "0:a?",
            "-map_metadata",
            "-1",
            "-map_chapters",
            "-1",
            "-sn",
            "-dn",
            *_stream_copy_video_args(vcodec),
            *[
                item
                for index in range(len(audio))
                for item in (f"-metadata:s:a:{index}", "encoder=")
            ],
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-flags:a",
            "+bitexact",
            "-fflags",
            "+bitexact",
            "-movflags",
            "+faststart",
            "-max_muxing_queue_size",
            "4096",
            os.fspath(tmp_out),
        ]
        return args, "remux-audio"

    return _deep_transcode_args(source, tmp_out, probe, out_ext=".mp4"), "transcode"


# ---------------------------------------------------------------------------
# Process helpers
# ---------------------------------------------------------------------------


def _make_temp_in(workdir: Path, suffix: str) -> Path:
    """Create an empty 0600 output file inside a private work directory."""
    tmp_path = workdir / f"output{suffix}"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    return tmp_path


def _processing_timeout(source: Path) -> float:
    """Configurable, size-aware processing deadline for FFmpeg jobs."""
    override = os.environ.get("TRACEWIPER_FFMPEG_TIMEOUT")
    if override:
        try:
            return max(0.1, float(override))
        except ValueError:
            pass
    try:
        size_mb = max(1.0, source.stat().st_size / (1024 * 1024))
    except OSError:
        size_mb = 1.0
    return min(6 * 3600.0, 300.0 + 2.0 * size_mb)


_MP4_CONTAINER_BOXES = {b"moov", b"trak", b"mdia", b"minf", b"stbl"}
_VISUAL_SAMPLE_ENTRIES = {
    b"avc1",
    b"avc3",
    b"hvc1",
    b"hev1",
    b"av01",
    b"vp08",
    b"vp09",
    b"mp4v",
    b"mjpg",
    b"encv",
}


def _strip_mp4_compressor_names(path: Path) -> None:
    """Zero the 32-byte compressor name in MP4/MOV visual sample entries in place.

    FFmpeg 7 (and some older builds) leave strings like ``Lavc libx264`` in the
    ``avc1`` sample entry even with ``+bitexact``; ffprobe exposes that field as
    the stream ``encoder`` tag. Only box headers and tiny ``stsd`` payloads are
    read, and only the 32-byte name fields are overwritten, so memory use stays
    tiny and all chunk offsets/faststart layout remain valid.
    """
    zero_name = b"\x00" * 32

    try:
        fh = open(path, "r+b")
    except OSError:
        return

    with fh:
        try:
            fh.seek(0, os.SEEK_END)
            file_size = fh.tell()

            def patch_stsd(start: int, end: int) -> None:
                length = end - start
                if length < 8 or length > 16 * 1024 * 1024:
                    return
                fh.seek(start)
                payload = bytearray(fh.read(length))
                if len(payload) != length:
                    return
                entry_count = int.from_bytes(payload[4:8], "big")
                pos = 8
                changed = False
                for _ in range(entry_count):
                    if pos + 8 > length:
                        break
                    size = int.from_bytes(payload[pos : pos + 4], "big")
                    fourcc = bytes(payload[pos + 4 : pos + 8])
                    if size < 8 or pos + size > length:
                        break
                    if fourcc in _VISUAL_SAMPLE_ENTRIES and size >= 86:
                        if payload[pos + 50 : pos + 82] != zero_name:
                            payload[pos + 50 : pos + 82] = zero_name
                            changed = True
                    pos += size
                if changed:
                    fh.seek(start)
                    fh.write(payload)

            def walk(start: int, end: int) -> None:
                pos = start
                while pos + 8 <= end:
                    fh.seek(pos)
                    header_bytes = fh.read(16)
                    if len(header_bytes) < 8:
                        break
                    size = int.from_bytes(header_bytes[0:4], "big")
                    typ = bytes(header_bytes[4:8])
                    header = 8
                    if size == 1:
                        if len(header_bytes) < 16:
                            break
                        size = int.from_bytes(header_bytes[8:16], "big")
                        header = 16
                    elif size == 0:
                        size = end - pos
                    if size < header or pos + size > end:
                        break
                    if typ == b"stsd":
                        patch_stsd(pos + header, pos + size)
                    elif typ in _MP4_CONTAINER_BOXES:
                        walk(pos + header, pos + size)
                    pos += size

            walk(0, file_size)
        except (OSError, ValueError):
            return


def _error_detail(stderr: str) -> str:
    lines = [line.strip() for line in stderr.strip().splitlines() if line.strip()]
    if not lines:
        return "FFmpeg failed without an error message."
    detail = lines[-1]
    return detail[:400]


def _clean_container_ext(ext: str) -> str:
    return {
        ".qt": ".mov",
        ".divx": ".avi",
        ".f4v": ".mp4",
    }.get(ext, ext)


def _run_attempt(
    args: list[str],
    tmp_path: Path,
    cancel_event: threading.Event | None,
    *,
    timeout: float | None = None,
) -> tuple[bool, bool, str]:
    """Run FFmpeg; return (ok, canceled, error)."""
    rc, stderr, canceled = run_ffmpeg(args, cancel_event=cancel_event, timeout=timeout)
    if canceled:
        tmp_path.unlink(missing_ok=True)
        return False, True, "Cancelled."
    if rc == 124:
        tmp_path.unlink(missing_ok=True)
        limit = f"{timeout:.0f}s" if timeout else "the processing deadline"
        return False, False, f"FFmpeg timed out after {limit}."
    if rc != 0 or not tmp_path.is_file() or tmp_path.stat().st_size == 0:
        tmp_path.unlink(missing_ok=True)
        return False, False, _error_detail(stderr)
    if tmp_path.suffix.lower() in MP4_FAMILY_EXTENSIONS:
        _strip_mp4_compressor_names(tmp_path)
    return True, False, ""


def _removed_summary(removed: list[str]) -> str:
    if removed:
        return f"Removed {', '.join(removed)}."
    return "No FFprobe-visible container/stream metadata found; file rewritten clean."


# ---------------------------------------------------------------------------
# Public cleaning entry point
# ---------------------------------------------------------------------------


_LOSSLESS_SAFE_EXTENSIONS = {".mp4", ".m4v", ".mov", ".qt", ".3gp", ".3g2"}


def _lossless_block_reason(ext: str, probe: dict[str, Any]) -> str:
    """Return why a file cannot use the structurally-audited lossless video path.

    Lossless mode still re-encodes any audio to fresh AAC because in-band audio
    bitstream metadata cannot be structurally audited.
    """
    if ext not in _LOSSLESS_SAFE_EXTENSIONS:
        return "Lossless remux is only supported for MP4/MOV-family containers; re-encoded to MP4."
    vstream = _primary_video_stream(probe)
    vcodec = str((vstream or {}).get("codec_name", ""))
    if vcodec not in ("h264", "hevc"):
        return f"Video codec '{vcodec or 'unknown'}' cannot be structurally audited for lossless remux; re-encoded to MP4."
    return ""


def clean_video(
    source: str | Path,
    output_dir: str | Path | None = None,
    *,
    deep_clean: bool = True,
    cancel_event: threading.Event | None = None,
) -> ProcessResult:
    """Clean a video, deep re-encoding to H.264/AAC MP4 by default.

    Pass ``deep_clean=False`` for the faster lossless-video path: an audited
    H.264/HEVC video bitstream is copied and audio is re-encoded to fresh AAC.
    Any residual codec-level encoder/device markers or unremovable metadata
    cause the lossless path to fall back to Deep clean automatically.
    """
    source = Path(source)
    result = ProcessResult(source=source, kind=MediaKind.VIDEO, action=Action.CLEAN, success=False)
    if not source.is_file():
        result.error = "Source file does not exist."
        return result
    if cancel_event is not None and cancel_event.is_set():
        result.canceled = True
        result.error = "Cancelled."
        return result

    dest_dir = Path(output_dir) if output_dir is not None else source.parent
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        result.error = f"Could not create output folder: {exc}"
        return result
    ext = source.suffix.lower()

    try:
        probe = run_ffprobe_json(source, cancel_event=cancel_event)
        if _primary_video_stream(probe) is None:
            raise VideoCleanError("No video stream found.")
        removed = _inspect_from_probe(probe)
    except (ToolError, VideoCleanError) as exc:
        if cancel_event is not None and cancel_event.is_set():
            result.canceled = True
            result.error = "Cancelled."
        else:
            result.error = str(exc)
        return result

    fallback_reason: str | None = None
    lossless_block = _lossless_block_reason(ext, probe) if not deep_clean else ""
    timeout = _processing_timeout(source)

    if not deep_clean and not lossless_block:
        out_ext = _clean_container_ext(ext)
        try:
            workdir = create_private_workdir(dest_dir)
        except OSError as exc:
            result.error = f"Could not create temporary work folder: {exc}"
            return result
        try:
            tmp_path = _make_temp_in(workdir, out_ext)
            ok, canceled, error = _run_attempt(
                _remux_args(source, tmp_path, probe, out_ext),
                tmp_path,
                cancel_event,
                timeout=timeout,
            )
            if canceled:
                result.canceled = True
                result.error = "Cancelled."
                return result
            if ok:
                expected_stat = os.lstat(tmp_path)
                # Verify the temp file BEFORE publishing it under its final name.
                report = verify_video(tmp_path, cancel_event=cancel_event)
                if cancel_event is not None and cancel_event.is_set():
                    result.canceled = True
                    result.error = "Cancelled."
                    return result
                if report.verified:
                    try:
                        published = publish_output(
                            tmp_path,
                            dest_dir,
                            source.stem,
                            "_clean",
                            out_ext,
                            expected_stat=expected_stat,
                        )
                    except OSError as exc:
                        result.error = f"Could not save output: {exc}"
                        return result
                    result.success = True
                    result.output = published
                    result.method = "lossless"
                    result.removed = removed
                    result.verification = report
                    result.message = _removed_summary(removed) + (
                        " Lossless mode copies the audited video bitstream and re-encodes audio to fresh AAC; "
                        "use Deep clean to remove codec-internal video encoder strings too."
                    )
                    return result
                fallback_reason = "Lossless remux could not be verified clean: " + "; ".join(report.issues)
            else:
                fallback_reason = f"Lossless remux failed: {error}"
        except OSError as exc:
            result.error = f"Could not create temporary file: {exc}"
            return result
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

        if cancel_event is not None and cancel_event.is_set():
            result.canceled = True
            result.error = "Cancelled."
            return result
    elif not deep_clean:
        fallback_reason = lossless_block or "Lossless remux cannot be guaranteed metadata-free; re-encoded to MP4."

    # Deep clean path (also used as a fallback when lossless remux is not possible).
    method = "deep-fallback" if (not deep_clean and fallback_reason) else "deep"
    try:
        workdir = create_private_workdir(dest_dir)
    except OSError as exc:
        result.error = f"Could not create temporary work folder: {exc}"
        result.fallback_reason = fallback_reason
        return result
    try:
        try:
            tmp_path = _make_temp_in(workdir, ".mp4")
        except OSError as exc:
            result.error = f"Could not create temporary file: {exc}"
            result.fallback_reason = fallback_reason
            return result
        args = _deep_transcode_args(source, tmp_path, probe, out_ext=".mp4")
        ok, canceled, error = _run_attempt(args, tmp_path, cancel_event, timeout=timeout)
        if canceled:
            result.canceled = True
            result.error = "Cancelled."
            return result
        if not ok:
            result.error = f"Deep clean failed: {error}"
            if fallback_reason:
                result.fallback_reason = fallback_reason
            return result
        expected_stat = os.lstat(tmp_path)
        report = verify_video(tmp_path, cancel_event=cancel_event)
        if cancel_event is not None and cancel_event.is_set():
            result.canceled = True
            result.error = "Cancelled."
            return result
        if not report.verified:
            result.error = report.as_text()
            result.verification = report
            result.fallback_reason = fallback_reason
            return result
        try:
            published = publish_output(
                tmp_path,
                dest_dir,
                source.stem,
                "_clean",
                ".mp4",
                expected_stat=expected_stat,
            )
        except OSError as exc:
            result.error = f"Could not save output: {exc}"
            result.fallback_reason = fallback_reason
            return result
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    result.success = True
    result.output = published
    result.method = method
    result.removed = removed
    result.verification = report
    result.fallback_reason = fallback_reason
    result.message = _removed_summary(removed)
    if fallback_reason:
        result.message += " Lossless remux was not possible, so the video was re-encoded to MP4."
    return result


# ---------------------------------------------------------------------------
# Public converter entry point
# ---------------------------------------------------------------------------


def convert_video(
    source: str | Path,
    output_dir: str | Path | None = None,
    *,
    cancel_event: threading.Event | None = None,
    force_transcode: bool = True,
) -> ProcessResult:
    """Convert a video to MP4, fully re-encoding to H.264/AAC by default.

    Pass ``force_transcode=False`` for smart remux/transcode. Either way the
    output is metadata-cleaned and independently verified.
    """
    source = Path(source)
    result = ProcessResult(source=source, kind=MediaKind.VIDEO, action=Action.CONVERT, success=False)
    if not source.is_file():
        result.error = "Source file does not exist."
        return result
    if cancel_event is not None and cancel_event.is_set():
        result.canceled = True
        result.error = "Cancelled."
        return result

    dest_dir = Path(output_dir) if output_dir is not None else source.parent
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        result.error = f"Could not create output folder: {exc}"
        return result
    try:
        probe = run_ffprobe_json(source, cancel_event=cancel_event)
        if _primary_video_stream(probe) is None:
            raise VideoCleanError("No video stream found.")
        removed = _inspect_from_probe(probe)
    except (ToolError, VideoCleanError) as exc:
        if cancel_event is not None and cancel_event.is_set():
            result.canceled = True
            result.error = "Cancelled."
        else:
            result.error = str(exc)
        return result

    fallback_reason: str | None = None
    timeout = _processing_timeout(source)
    attempts: list[tuple[str, str]] = []
    if force_transcode:
        attempts.append(("force", "transcode"))
    else:
        attempts.append(("smart", ""))
        attempts.append(("fallback", "transcode-fallback"))

    for attempt_name, method in attempts:
        try:
            workdir = create_private_workdir(dest_dir)
        except OSError as exc:
            result.error = f"Could not create temporary work folder: {exc}"
            result.fallback_reason = fallback_reason
            return result
        try:
            try:
                tmp_path = _make_temp_in(workdir, ".mp4")
            except OSError as exc:
                result.error = f"Could not create temporary file: {exc}"
                result.fallback_reason = fallback_reason
                return result
            if attempt_name == "smart":
                args, method = _smart_convert_args(source, tmp_path, probe)
            else:
                args = _deep_transcode_args(source, tmp_path, probe, out_ext=".mp4")
            ok, canceled, error = _run_attempt(args, tmp_path, cancel_event, timeout=timeout)
            if canceled:
                result.canceled = True
                result.error = "Cancelled."
                return result
            if not ok:
                if attempt_name == "smart":
                    fallback_reason = f"Smart conversion failed: {error}"
                    continue
                result.error = f"Conversion failed: {error}"
                result.fallback_reason = fallback_reason
                return result
            expected_stat = os.lstat(tmp_path)
            # Verify the temp file BEFORE publishing it under its final name.
            report = verify_video(tmp_path, cancel_event=cancel_event)
            if cancel_event is not None and cancel_event.is_set():
                result.canceled = True
                result.error = "Cancelled."
                return result
            if report.verified:
                try:
                    published = publish_output(
                        tmp_path,
                        dest_dir,
                        source.stem,
                        "_converted",
                        ".mp4",
                        expected_stat=expected_stat,
                    )
                except OSError as exc:
                    result.error = f"Could not save output: {exc}"
                    result.fallback_reason = fallback_reason
                    return result
                result.success = True
                result.output = published
                result.method = method
                result.removed = removed
                result.verification = report
                result.fallback_reason = fallback_reason
                result.message = _removed_summary(removed)
                if fallback_reason:
                    result.message += " The smart remux was not possible, so it was transcoded to H.264/AAC."
                elif method in ("remux", "remux-audio"):
                    result.message += (
                        " Smart mode copies the audited video bitstream and re-encodes audio to fresh AAC; "
                        "tick Always re-encode for codec-level scrubbing."
                    )
                return result
            if attempt_name == "smart":
                fallback_reason = "Smart conversion could not be verified clean: " + "; ".join(report.issues)
                continue
            result.error = report.as_text()
            result.verification = report
            result.fallback_reason = fallback_reason
            return result
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    result.error = "Conversion failed."
    return result
