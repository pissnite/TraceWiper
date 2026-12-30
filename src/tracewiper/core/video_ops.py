"""Video metadata inspection, cleaning, smart MP4 conversion, and verification."""

from __future__ import annotations

import os
import re
import select
import signal
import stat
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from .constants import (
    MP4_FAMILY_EXTENSIONS,
    cleanup_workdir,
    create_private_workdir,
    publish_output,
)
from .models import Action, MediaKind, ProcessResult, VerificationReport
from .tools import (
    ToolError,
    _child_env,
    env_value,
    ffmpeg_path,
    file_input_options,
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
MAX_AUDIO_STREAMS = 8
ALLOWED_INPUT_FORMATS = {
    "mov", "mp4", "m4a", "3gp", "3g2", "mj2",
    "matroska", "webm", "avi", "flv", "asf",
    "mpeg", "mpegts", "mpegvideo", "vob", "ogg", "mxf",
}


def _env_mb(name: str, default_mb: int, *, max_mb: int) -> int:
    raw = env_value(name)
    if raw is None:
        return default_mb * 1024 * 1024
    try:
        value = int(float(raw))
    except (ValueError, TypeError):
        return default_mb * 1024 * 1024
    if not (1 <= value <= max_mb):
        return default_mb * 1024 * 1024
    return value * 1024 * 1024


MAX_VIDEO_INPUT_BYTES = _env_mb("TRACEWIPER_MAX_VIDEO_INPUT_MB", 16384, max_mb=65536)
MAX_VIDEO_OUTPUT_BYTES = _env_mb("TRACEWIPER_MAX_VIDEO_OUTPUT_MB", 32768, max_mb=65536)

ALLOWED_FORMAT_TAGS = {"major_brand", "minor_version", "compatible_brands"}
GENERIC_HANDLER_NAMES = {
    "videohandler",
    "soundhandler",
    "core media video",
    "core media audio",
    "core media data handler",
    "datahandler",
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


def _validate_probe(probe: dict[str, Any]) -> None:
    fmt = probe.get("format", {})
    format_name = str(fmt.get("format_name", ""))
    names = {part.strip() for part in format_name.split(",") if part.strip()}
    if not names or any(name not in ALLOWED_INPUT_FORMATS for name in names):
        raise VideoCleanError(
            f"Unsupported or unsafe input container format: {format_name or 'unknown'}"
        )
    audio_count = len(_audio_streams(probe))
    if audio_count > MAX_AUDIO_STREAMS:
        raise VideoCleanError(
            f"Too many audio streams ({audio_count}; limit: {MAX_AUDIO_STREAMS})."
        )


_MISSING_DECODER_RE = re.compile(
    r"(?:no decoder found for|unknown decoder)\s*:?\s*['\"]?([A-Za-z0-9_.-]+)",
    re.IGNORECASE,
)


def _missing_decoder_codecs(error: str) -> set[str]:
    """Extract codec names FFmpeg reported as having no decoder."""
    return {match.group(1).strip().lower() for match in _MISSING_DECODER_RE.finditer(error or "")}


def _filter_unsupported_audio(
    probe: dict[str, Any],
    blocked_codecs: set[str],
) -> tuple[dict[str, Any], list[str]]:
    """Return a probe with undecodable audio streams removed, plus their codecs.

    ``_tracewiper_audio_map`` records the original 0-based audio ordinals of the
    kept streams so command builders can map them explicitly instead of using
    ``0:a?`` (which would still try to decode an unsupported track).
    """
    if not blocked_codecs:
        return probe, []
    blocked = {str(codec).strip().lower() for codec in blocked_codecs}
    kept_streams: list[dict[str, Any]] = []
    selected_ordinals: list[int] = []
    skipped: list[str] = []
    audio_ordinal = 0
    for stream in probe.get("streams", []):
        if stream.get("codec_type") == "audio":
            codec = str(stream.get("codec_name", "")).strip().lower()
            if codec in blocked:
                skipped.append(codec or "unknown")
                audio_ordinal += 1
                continue
            selected_ordinals.append(audio_ordinal)
            audio_ordinal += 1
        kept_streams.append(stream)
    filtered = dict(probe)
    filtered["streams"] = kept_streams
    filtered["_tracewiper_audio_map"] = selected_ordinals
    return filtered, skipped


def _skipped_audio_note(skipped: list[str]) -> str:
    if not skipped:
        return ""
    counts: dict[str, int] = {}
    for codec in skipped:
        counts[codec] = counts.get(codec, 0) + 1
    detail = ", ".join(
        f"{codec} x{count}" if count > 1 else codec
        for codec, count in counts.items()
    )
    return f" Skipped {len(skipped)} audio track(s) that FFmpeg cannot decode ({detail})."


def _skipped_audio_labels(skipped: list[str]) -> list[str]:
    labels: list[str] = []
    for codec in skipped:
        label = f"Unsupported audio track ({codec})"
        if label not in labels:
            labels.append(label)
    return labels


def _audio_map(probe: dict[str, Any]) -> list[int]:
    mapping = probe.get("_tracewiper_audio_map")
    if isinstance(mapping, list):
        result: list[int] = []
        for item in mapping:
            try:
                ordinal = int(item)
            except (TypeError, ValueError):
                continue
            if ordinal >= 0:
                result.append(ordinal)
        return result
    return list(range(len(_audio_streams(probe))))


def _audio_map_args(probe: dict[str, Any]) -> list[str]:
    args: list[str] = []
    for ordinal in _audio_map(probe):
        args += ["-map", f"0:a:{ordinal}?"]
    return args


def _check_video_input_size(path: Path) -> None:
    try:
        size = path.stat().st_size
    except OSError:
        return
    if size > MAX_VIDEO_INPUT_BYTES:
        raise VideoCleanError(
            f"Video is too large (limit: {MAX_VIDEO_INPUT_BYTES // (1024 * 1024)} MB input)."
        )


def _output_budget_for(source: Path) -> int:
    try:
        source_size = source.stat().st_size
    except OSError:
        source_size = 0
    return min(MAX_VIDEO_OUTPUT_BYTES, max(256 * 1024 * 1024, source_size * 8 + 64 * 1024 * 1024))


def _ffmpeg_input(path: str | Path) -> str:
    return os.fspath(Path(path).expanduser().resolve())


def inspect_video_metadata(path: str | Path) -> list[str]:
    probe = run_ffprobe_json(path)
    _validate_probe(probe)
    return _inspect_from_probe(probe)


# ---------------------------------------------------------------------------
# Stream-level SEI verification
# ---------------------------------------------------------------------------


def _kill_group(proc: subprocess.Popen) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        if proc.returncode is not None:
            return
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


H264_ALLOWED_NAL_TYPES = set(range(1, 6)) | {7, 8, 9, 10, 11}
HEVC_ALLOWED_NAL_TYPES = set(range(0, 36)) | {36, 37}


def _scan_annexb_stream(
    cmd: list[str],
    codec: str,
    timeout: float = 300.0,
    cancel_event: threading.Event | None = None,
) -> bool | None:
    """Return True if SEI/filler/unsupported NAL units are present, False if none.

    VCL, SPS, PPS, VPS, AUD and EOS/EOB terminator NAL types are structural.
    """
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            env=_child_env(),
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
                    is_metadata_nal = (byte & 0x1F) not in H264_ALLOWED_NAL_TYPES
                else:
                    is_metadata_nal = ((byte >> 1) & 0x3F) not in HEVC_ALLOWED_NAL_TYPES
                if is_metadata_nal:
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
        "-max_alloc",
        "268435456",
        "-protocol_whitelist",
        "file,crypto,data",
        *file_input_options(path),
        "-i",
        _ffmpeg_input(path),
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
    b"moov", b"trak", b"mdia", b"minf", b"stbl", b"edts", b"dinf",
    b"mvex", b"moof", b"traf", b"mfra",
}
_MP4_STRUCTURAL_CHILDREN = {
    b"mvhd", b"tkhd", b"mdhd", b"vmhd", b"smhd", b"nmhd", b"gmhd",
    b"gmin", b"text", b"tmcd", b"dref", b"url ", b"urn ", b"stts",
    b"ctts", b"cslg", b"stsc", b"stsz", b"stz2", b"stco", b"co64", b"stss",
    b"stsh", b"padb", b"sdtp", b"sbgp", b"sgpd", b"subs", b"saiz", b"saio",
    b"stps", b"elst", b"mehd", b"trex", b"trep", b"mfhd", b"tfhd", b"tfdt",
    b"trun", b"senc", b"tfra", b"mfro", b"tref", b"iods", b"ctab", b"clef",
    b"prof", b"enof", b"load", b"imap", b"wide",
}
_MP4_TOP_LEVEL_STRUCTURAL = {b"ftyp", b"mdat", b"sidx", b"styp"}
_VISUAL_SAMPLE_ENTRIES = {
    b"avc1", b"avc3", b"hvc1", b"hev1", b"av01", b"vp08", b"vp09",
    b"mp4v", b"mjpg", b"encv",
}
_AUDIO_SAMPLE_ENTRIES = {
    b"mp4a", b"ac-3", b"ec-3", b"Opus", b"fLaC", b"alac", b"mp3 ",
    b"sowt", b"twos", b"lpcm", b"ulaw", b"alaw", b"wave",
}
_MP4_SAMPLE_CHILDREN = {
    b"avcC", b"hvcC", b"vvcC", b"av1C", b"colr", b"pasp", b"clap",
    b"fiel", b"ccst", b"btrt", b"esds", b"chan", b"alac", b"dfLa",
    b"dOps", b"dac3", b"dec3", b"enda", b"srat", b"saio", b"saiz",
    b"sinf", b"frma", b"schm", b"schi", b"tenc", b"tapt", b"clef",
    b"prof", b"enof", b"wave", b"pasp", b"amve", b"mp4a",
}


def _audit_state_tick(state: dict[str, Any], issues: list[str]) -> bool:
    cancel = state.get("cancel")
    if cancel is not None and cancel.is_set():
        issues.append("MP4 box audit cancelled.")
        return False
    if time.monotonic() > state["deadline"]:
        issues.append("MP4 box audit timed out.")
        return False
    state["boxes"] += 1
    if state["boxes"] > state["max_boxes"]:
        issues.append("MP4 box audit box-count limit exceeded.")
        return False
    return True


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


def _audit_ftyp_payload(payload: bytes, label: str, issues: list[str]) -> None:
    if len(payload) < 8 or (len(payload) - 8) % 4 != 0:
        issues.append(f"Malformed MP4 {label} brand table.")
        return
    brands = [payload[:4]] + [payload[i : i + 4] for i in range(8, len(payload), 4)]
    for brand in brands:
        if any(b < 0x20 or b > 0x7E for b in brand):
            issues.append(f"Malformed MP4 {label} brand value.")
            return


def _audit_hdlr(data: bytes, start: int, end: int, path: str, issues: list[str], state: dict[str, Any]) -> None:
    if end - start > 24 + 32:
        issues.append(f"Oversized MP4 hdlr box: {path}")
    raw = data[start + 24 : end] if end - start > 24 else b""
    if raw and 1 <= raw[0] <= len(raw) - 1:
        pascal_len = raw[0]
        remainder = raw[1 + pascal_len :].strip(b"\x00")
        if not remainder:
            raw = raw[1 : 1 + pascal_len]  # QuickTime Pascal-style handler name
    name = raw.split(b"\x00", 1)[0].strip()
    if not name:
        return
    try:
        text = name.decode("ascii")
    except UnicodeDecodeError:
        issues.append(f"Non-ASCII MP4 handler name: {path}")
        return
    if text.lower() not in GENERIC_HANDLER_NAMES and text.lower() not in {"mdir", "core media metadata"}:
        issues.append(f"Non-generic MP4 handler name: {path}")


def _audit_sample_children(
    data: bytes, start: int, end: int, path: str, issues: list[str], state: dict[str, Any], depth: int
) -> None:
    if depth > 32:
        issues.append(f"MP4 sample-entry nesting too deep: {path}")
        return
    pos = start
    while pos < end:
        if not _audit_state_tick(state, issues):
            return
        if end - pos < 8:
            if not any(data[pos:end]):
                return  # all-zero padding inside sample entry
            issues.append(f"Malformed/truncated MP4 sample-entry child box in {path}")
            return
        if not any(data[pos : pos + 4]):
            # Trailing all-zero QuickTime padding (no payload).
            if not any(data[pos:end]):
                return
        if end - pos < 8:
            issues.append(f"Malformed/truncated MP4 sample-entry child box in {path}")
            return
        parsed = _box_size_type(data[pos : pos + 16])
        if parsed is None:
            issues.append(f"Malformed MP4 sample-entry box in {path}")
            return
        size, typ, header = parsed
        if size == -1:
            size = end - pos
        if size < header or pos + size > end:
            issues.append(f"Malformed/truncated MP4 sample-entry child box in {path}")
            return
        here = f"{path}/{typ.decode('latin1', 'replace')}"
        if typ == b"\x00\x00\x00\x00" and size == header:
            pos += size
            continue  # 8-byte null padding atom inside a QuickTime wave box
        if typ in (b"uuid", b"XMP_", b"XMP ", b"keys"):
            issues.append(f"MP4 sample-entry metadata box: {here}")
        elif typ in (b"meta",):
            _audit_mp4_meta(data, pos + header, pos + size, here, issues, state, depth + 1)
        elif typ == b"wave":
            _audit_sample_children(data, pos + header, pos + size, here, issues, state, depth + 1)
        elif typ[:1] == b"\xa9":
            issues.append(f"QuickTime metadata atom: {here}")
        elif typ in _MP4_SAMPLE_CHILDREN:
            pass
        else:
            issues.append(f"Unexpected MP4 sample-entry child box: {here}")
        pos += size


def _audit_stsd(
    data: bytes, start: int, end: int, path: str, issues: list[str], state: dict[str, Any], depth: int
) -> None:
    if end - start < 8:
        issues.append(f"Malformed MP4 stsd box: {path}")
        return
    entry_count = int.from_bytes(data[start + 4 : start + 8], "big")
    if entry_count > 4096:
        issues.append(f"MP4 stsd entry-count limit exceeded: {path}")
        return
    pos = start + 8
    for _ in range(entry_count):
        if not _audit_state_tick(state, issues):
            return
        if end - pos < 8:
            issues.append(f"Malformed/truncated MP4 sample entry in {path}")
            return
        parsed = _box_size_type(data[pos : pos + 16])
        if parsed is None:
            issues.append(f"Malformed MP4 sample entry in {path}")
            return
        size, typ, header = parsed
        if size == -1:
            size = end - pos
        if size < header or pos + size > end:
            issues.append(f"Malformed/truncated MP4 sample entry in {path}")
            return
        here = f"{path}/{typ.decode('latin1', 'replace')}"
        if typ in _VISUAL_SAMPLE_ENTRIES:
            if size < 86:
                issues.append(f"Malformed MP4 visual sample entry: {here}")
            else:
                if any(data[pos + 50 : pos + 82]):
                    issues.append(f"MP4 compressor name remains: {here}")
                _audit_sample_children(data, pos + 86, pos + size, here, issues, state, depth + 1)
        elif typ in _AUDIO_SAMPLE_ENTRIES:
            version = int.from_bytes(data[pos + 16 : pos + 18], "big") if size >= 18 else 0
            child_offset = 36 + (16 if version == 1 else 36 if version == 2 else 0)
            if size < child_offset:
                issues.append(f"Malformed MP4 audio sample entry: {here}")
            else:
                _audit_sample_children(data, pos + child_offset, pos + size, here, issues, state, depth + 1)
        else:
            issues.append(f"Unexpected MP4 sample entry: {here}")
        pos += size
    if pos != end:
        issues.append(f"Malformed MP4 stsd trailing bytes: {path}")


def _audit_mp4_meta(
    data: bytes, start: int, end: int, path: str, issues: list[str], state: dict[str, Any], depth: int = 0
) -> None:
    """Audit ``meta``: allow hdlr plus an empty ilst/free shell; detect QT vs ISO."""
    if depth > 32:
        issues.append(f"MP4 meta nesting too deep: {path}")
        return
    if end - start < 4:
        issues.append(f"Malformed MP4 meta box: {path}")
        return
    # QuickTime meta atoms begin directly with a child box; ISO FullBox meta
    # begins with 4 bytes of version/flags before the first child.
    quicktime = False
    if end - start >= 8:
        first = _box_size_type(data[start : start + 16])
        if first is not None and first[1] in (b"hdlr", b"ilst", b"keys", b"free", b"skip"):
            quicktime = True
    pos = start if quicktime else start + 4
    while pos < end:
        if not _audit_state_tick(state, issues):
            return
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
            _audit_hdlr(data, pos + header, pos + size, here, issues, state)
        elif typ in (b"free", b"skip"):
            if size > header:
                issues.append(f"Non-empty MP4 padding box: {here}")
        elif typ == b"ilst":
            if size > header:
                issues.append(f"Non-empty MP4 metadata list: {here}")
        elif typ == b"meta":
            _audit_mp4_meta(data, pos + header, pos + size, here, issues, state, depth + 1)
        else:
            issues.append(f"Unexpected MP4 meta box: {here}")
        pos += size


def _audit_mp4_udta(
    data: bytes, start: int, end: int, path: str, issues: list[str], state: dict[str, Any], depth: int = 0
) -> None:
    """Audit QuickTime ``udta``: allow only an empty meta shell or free padding."""
    if depth > 32:
        issues.append(f"MP4 udta nesting too deep: {path}")
        return
    pos = start
    while pos < end:
        if not _audit_state_tick(state, issues):
            return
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
            _audit_mp4_meta(data, pos + header, pos + size, here, issues, state, depth + 1)
        elif typ in (b"free", b"skip"):
            if size > header:
                issues.append(f"Non-empty QuickTime padding box: {here}")
        else:
            issues.append(f"QuickTime udta metadata box: {here}")
        pos += size


def _audit_mp4_tree(
    data: bytes, start: int, end: int, path: str, issues: list[str], state: dict[str, Any], depth: int = 0
) -> None:
    if depth > 32:
        issues.append(f"MP4 box nesting too deep: {path}")
        return
    pos = start
    while pos < end:
        if not _audit_state_tick(state, issues):
            return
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
            _audit_mp4_meta(data, payload_start, payload_end, here, issues, state, depth + 1)
        elif typ == b"udta":
            _audit_mp4_udta(data, payload_start, payload_end, here, issues, state, depth + 1)
        elif typ == b"hdlr":
            _audit_hdlr(data, payload_start, payload_end, here, issues, state)
        elif typ == b"stsd":
            _audit_stsd(data, payload_start, payload_end, here, issues, state, depth + 1)
        elif typ in _MP4_CONTAINERS:
            _audit_mp4_tree(data, payload_start, payload_end, here, issues, state, depth + 1)
        elif typ in _MP4_STRUCTURAL_CHILDREN:
            pass
        else:
            issues.append(f"Unexpected MP4 child box: {here}")
        pos += size


def _mp4_metadata_box_issues(
    path: Path,
    *,
    cancel_event: threading.Event | None = None,
    deadline_seconds: float = 30.0,
) -> list[str]:
    """Audit ISO-BMFF boxes directly, beyond what ffprobe exposes.

    Fails closed on malformed/truncated/unknown boxes, unreadable data,
    size-limited sections, non-empty padding, sample-entry compressor names
    and nested metadata, with deadline/cancellation/depth/box-count bounds.
    """
    issues: list[str] = []
    state: dict[str, Any] = {
        "cancel": cancel_event,
        "deadline": time.monotonic() + deadline_seconds,
        "boxes": 0,
        "max_boxes": 200000,
    }
    try:
        file_size = path.stat().st_size
        if file_size < 8:
            return ["Malformed MP4: file is too small to contain boxes."]
        with open(path, "rb") as handle:
            pos = 0
            saw_moov = False
            saw_media = False
            while pos < file_size:
                if not _audit_state_tick(state, issues):
                    break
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
                        _audit_mp4_tree(payload, 0, len(payload), "moov", issues, state)
                elif typ == b"moof":
                    saw_media = True
                    payload = _read_box_payload(
                        handle, pos + length, payload_len, "moof", issues, limit=256 * 1024 * 1024
                    )
                    if payload is not None:
                        _audit_mp4_tree(payload, 0, len(payload), "moof", issues, state)
                elif typ == b"mfra":
                    payload = _read_box_payload(
                        handle, pos + length, payload_len, "mfra", issues, limit=64 * 1024 * 1024
                    )
                    if payload is not None:
                        _audit_mp4_tree(payload, 0, len(payload), "mfra", issues, state)
                elif typ == b"mdat":
                    saw_media = True
                elif typ in (b"ftyp", b"styp"):
                    payload = _read_box_payload(
                        handle, pos + length, payload_len, label, issues, limit=1024 * 1024
                    )
                    if payload is not None:
                        _audit_ftyp_payload(payload, label, issues)
                elif typ == b"sidx":
                    if payload_len < 22:
                        issues.append("Malformed MP4 sidx box.")
                elif typ == b"udta":
                    payload = _read_box_payload(
                        handle, pos + length, payload_len, "udta", issues, limit=64 * 1024 * 1024
                    )
                    if payload is not None:
                        _audit_mp4_udta(payload, 0, len(payload), "udta", issues, state)
                elif typ == b"meta":
                    payload = _read_box_payload(
                        handle, pos + length, payload_len, "meta", issues, limit=64 * 1024 * 1024
                    )
                    if payload is not None:
                        _audit_mp4_meta(payload, 0, len(payload), "meta", issues, state)
                elif typ in (b"uuid", b"XMP_", b"XMP "):
                    issues.append(f"Top-level MP4 metadata box: {label}")
                elif typ in (b"free", b"skip", b"wide"):
                    if payload_len > 0:
                        issues.append(f"Non-empty top-level MP4 padding box: {label}")
                elif typ in _MP4_TOP_LEVEL_STRUCTURAL:
                    pass
                elif typ in _MP4_CONTAINERS:
                    issues.append(f"Unexpected top-level MP4 container box: {label}")
                    payload = _read_box_payload(
                        handle, pos + length, payload_len, label, issues, limit=16 * 1024 * 1024
                    )
                    if payload is not None:
                        _audit_mp4_tree(payload, 0, len(payload), label, issues, state)
                else:
                    issues.append(f"Unexpected top-level MP4 box: {label}")
                pos += size
            if pos != file_size and not any("Malformed" in i or "truncated" in i or "limit" in i for i in issues):
                issues.append("Malformed MP4: unparsed trailing bytes.")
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
        _validate_probe(probe)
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
                    if not re.fullmatch(r"[a-z]{3}", str(value).strip()):
                        bad_stream_tags.append(f"stream {index}: invalid language tag")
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
                issues.append(
                    f"{vcodec.upper()} stream-level SEI/metadata or non-structural NAL units remain"
                )
            elif sei is False:
                stream_check = "sei_free"
            else:
                stream_check = "error"
                issues.append(f"Could not verify {vcodec.upper()} stream-level SEI absence")
        else:
            stream_check = "not_applicable"

        if any(tag in format_name for tag in ("mp4", "mov", "m4a", "3gp", "3g2", "mj2")):
            box_issues = _mp4_metadata_box_issues(path, cancel_event=cancel_event)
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


def _language_args(probe: dict[str, Any]) -> list[str]:
    args: list[str] = []
    if _primary_video_stream(probe) is not None:
        args += ["-metadata:s:v:0", "language=und"]
    for index in range(len(_audio_streams(probe))):
        args += [f"-metadata:s:a:{index}", "language=und"]
    return args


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


def _x264_thread_count(vstream: dict[str, Any]) -> int:
    """Bound x264 frame threads so 4K/8K transcodes fit the child memory budget."""
    try:
        width = max(0, int(vstream.get("width") or 0))
        height = max(0, int(vstream.get("height") or 0))
    except (TypeError, ValueError):
        width = height = 0
    pixels = width * height
    cpus = os.cpu_count() or 4
    if pixels >= 20_000_000:  # 8K and larger
        cap = 4
    elif pixels >= 7_000_000:  # 4K
        cap = 8
    elif pixels >= 2_000_000:  # 1080p
        cap = 12
    else:
        cap = 16
    return max(1, min(cpus, cap))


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
    h264_remove = "|".join(str(t) for t in range(6, 32) if t not in H264_ALLOWED_NAL_TYPES)
    args: list[str] = [
        "-i",
        _ffmpeg_input(source),
        "-map",
        "0:V:0?",
        *_audio_map_args(probe),
        "-map_metadata",
        "-1",
        "-map_chapters",
        "-1",
        "-sn",
        "-dn",
        "-metadata:s:v:0",
        "encoder=",
        *_language_args(probe),
        "-c:v",
        "libx264",
        "-threads",
        str(_x264_thread_count(vstream)),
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
        f"filter_units=remove_types={h264_remove}",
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
        remove = "|".join(str(t) for t in range(6, 32) if t not in H264_ALLOWED_NAL_TYPES)
        return ["-c:v", "copy", "-bsf:v", f"filter_units=remove_types={remove}"]
    if vcodec == "hevc":
        remove = "|".join(str(t) for t in range(36, 64) if t not in HEVC_ALLOWED_NAL_TYPES)
        return ["-c:v", "copy", "-bsf:v", f"filter_units=remove_types={remove}"]
    return ["-c:v", "copy"]


def _remux_args(source: Path, tmp_out: Path, probe: dict[str, Any], out_ext: str) -> list[str]:
    vstream = _primary_video_stream(probe)
    if vstream is None:
        raise VideoCleanError("No video stream found.")
    vcodec = str(vstream.get("codec_name", ""))
    audio = _audio_streams(probe)
    args: list[str] = [
        "-i",
        _ffmpeg_input(source),
        "-map",
        "0:V:0?",
        *_audio_map_args(probe),
        "-map_metadata",
        "-1",
        "-map_chapters",
        "-1",
        "-sn",
        "-dn",
        *_language_args(probe),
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
            _ffmpeg_input(source),
            "-map",
            "0:V:0?",
            *_audio_map_args(probe),
            "-map_metadata",
            "-1",
            "-map_chapters",
            "-1",
            "-sn",
            "-dn",
            *_language_args(probe),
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
            _ffmpeg_input(source),
            "-map",
            "0:V:0?",
            *_audio_map_args(probe),
            "-map_metadata",
            "-1",
            "-map_chapters",
            "-1",
            "-sn",
            "-dn",
            *_language_args(probe),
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
    fd = os.open(
        tmp_path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
        0o600,
    )
    try:
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
    return tmp_path


def _fresh_temp_in(workdir: Path, suffix: str) -> Path:
    """Clear a previous failed attempt's temp output, then create a fresh one."""
    candidate = workdir / f"output{suffix}"
    try:
        candidate.unlink(missing_ok=True)
    except OSError:
        pass
    return _make_temp_in(workdir, suffix)


def _processing_timeout(source: Path) -> float:
    """Configurable, size-aware processing deadline for FFmpeg jobs."""
    override = env_value("TRACEWIPER_FFMPEG_TIMEOUT")
    if override:
        try:
            return min(6 * 3600.0, max(0.1, float(override)))
        except ValueError:
            pass
    try:
        size_mb = max(1.0, source.stat().st_size / (1024 * 1024))
    except OSError:
        size_mb = 1.0
    return min(6 * 3600.0, 300.0 + 2.0 * size_mb)


def _strip_mp4_compressor_names(path: Path) -> bool:
    """Zero the 32-byte compressor name in MP4/MOV visual sample entries in place.

    Returns False on any malformed structure or I/O failure so the caller can
    fail the attempt instead of silently publishing an unpatched output.
    """
    zero_name = b"\x00" * 32
    try:
        fh = open(path, "r+b")
    except OSError:
        return False
    saw_stsd = False
    try:
        with fh:
            fh.seek(0, os.SEEK_END)
            file_size = fh.tell()

            def patch_stsd(start: int, end: int) -> bool:
                length = end - start
                if length < 8 or length > 16 * 1024 * 1024:
                    return False
                fh.seek(start)
                payload = bytearray(fh.read(length))
                if len(payload) != length:
                    return False
                entry_count = int.from_bytes(payload[4:8], "big")
                if entry_count > 4096:
                    return False
                pos = 8
                changed = False
                for _ in range(entry_count):
                    if pos + 8 > length:
                        return False
                    size = int.from_bytes(payload[pos : pos + 4], "big")
                    fourcc = bytes(payload[pos + 4 : pos + 8])
                    if size < 8 or pos + size > length:
                        return False
                    if fourcc in _VISUAL_SAMPLE_ENTRIES:
                        if size < 86:
                            return False
                        if payload[pos + 50 : pos + 82] != zero_name:
                            payload[pos + 50 : pos + 82] = zero_name
                            changed = True
                    pos += size
                if pos != length:
                    return False
                if changed:
                    fh.seek(start)
                    fh.write(payload)
                return True

            stack = [(0, file_size, 0)]
            while stack:
                start, end, depth = stack.pop()
                if depth > 32:
                    return False
                pos = start
                while pos + 8 <= end:
                    fh.seek(pos)
                    header_bytes = fh.read(16)
                    if len(header_bytes) < 8:
                        return False
                    size = int.from_bytes(header_bytes[0:4], "big")
                    typ = bytes(header_bytes[4:8])
                    header = 8
                    if size == 1:
                        if len(header_bytes) < 16:
                            return False
                        size = int.from_bytes(header_bytes[8:16], "big")
                        header = 16
                    elif size == 0:
                        size = end - pos
                    if size < header or pos + size > end:
                        return False
                    if typ == b"stsd":
                        saw_stsd = True
                        if not patch_stsd(pos + header, pos + size):
                            return False
                    elif typ in _MP4_CONTAINERS:
                        stack.append((pos + header, pos + size, depth + 1))
                    pos += size
                if pos != end:
                    return False
            return saw_stsd
    except (OSError, ValueError):
        return False


def _error_detail(stderr: str) -> str:
    lines = [line.strip() for line in stderr.strip().splitlines() if line.strip()]
    if not lines:
        return "FFmpeg failed without an error message."
    decoder_lines = [line for line in lines if _MISSING_DECODER_RE.search(line)]
    detail = decoder_lines[-1] if decoder_lines else lines[-1]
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
    output_budget: int | None = None,
) -> tuple[bool, bool, str]:
    """Run FFmpeg; return (ok, canceled, error).

    The output is handed to FFmpeg as an inherited open file descriptor
    (``/proc/self/fd/N``) so a symlink planted at the temp path can never
    redirect FFmpeg's write to another file.
    """
    fd: int | None = None
    try:
        fd = os.open(tmp_path, os.O_RDWR | os.O_NOFOLLOW)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return False, False, "Temporary output is not a regular file."
        muxer = {
            ".mp4": "mp4",
            ".m4v": "mp4",
            ".mov": "mov",
            ".qt": "mov",
            ".3gp": "3gp",
            ".3g2": "3g2",
        }.get(tmp_path.suffix.lower(), "mp4")
        run_args = list(args[:-1])
        if "-f" not in run_args:
            run_args += ["-f", muxer]
        run_args.append(f"/proc/self/fd/{fd}")
        rc, stderr, canceled = run_ffmpeg(
            run_args,
            cancel_event=cancel_event,
            timeout=timeout,
            pass_fds=(fd,),
        )
    except OSError as exc:
        return False, False, f"Could not open temporary output safely: {exc}"
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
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
    if output_budget is not None and tmp_path.stat().st_size > output_budget:
        tmp_path.unlink(missing_ok=True)
        return False, False, "FFmpeg output exceeded the configured size budget."
    if tmp_path.suffix.lower() in MP4_FAMILY_EXTENSIONS:
        if not _strip_mp4_compressor_names(tmp_path):
            tmp_path.unlink(missing_ok=True)
            return False, False, "Could not scrub MP4 compressor names."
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
    cause the lossless path to fall back to Deep clean automatically. Audio
    streams FFmpeg cannot decode (for example Apple APAC spatial audio) are
    skipped and reported instead of failing the whole clean.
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
        _check_video_input_size(source)
        probe = run_ffprobe_json(source, cancel_event=cancel_event)
        _validate_probe(probe)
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
    output_budget = _output_budget_for(source)
    try:
        source_mode = stat.S_IMODE(source.stat().st_mode)
    except OSError:
        source_mode = None

    blocked_codecs: set[str] = set()
    skipped_codecs: list[str] = []

    def current_probe() -> dict[str, Any]:
        nonlocal skipped_codecs
        attempt_probe, skipped_codecs = _filter_unsupported_audio(probe, blocked_codecs)
        return attempt_probe

    def note_missing_decoder(error: str, attempt_probe: dict[str, Any]) -> bool:
        nonlocal blocked_codecs
        missing = _missing_decoder_codecs(error)
        if not missing:
            return False
        audio_codecs = {
            str(stream.get("codec_name", "")).strip().lower()
            for stream in _audio_streams(attempt_probe)
        }
        relevant = missing & audio_codecs
        if not relevant:
            return False
        new_blocked = blocked_codecs | relevant
        if new_blocked == blocked_codecs:
            return False
        blocked_codecs = new_blocked
        return True

    if not deep_clean and not lossless_block:
        out_ext = _clean_container_ext(ext)
        try:
            workdir = create_private_workdir(dest_dir)
        except OSError as exc:
            result.error = f"Could not create temporary work folder: {exc}"
            return result
        try:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    result.canceled = True
                    result.error = "Cancelled."
                    return result
                attempt_probe = current_probe()
                try:
                    tmp_path = _fresh_temp_in(workdir, out_ext)
                except OSError as exc:
                    result.error = f"Could not create temporary file: {exc}"
                    return result
                ok, canceled, error = _run_attempt(
                    _remux_args(source, tmp_path, attempt_probe, out_ext),
                    tmp_path,
                    cancel_event,
                    timeout=timeout,
                    output_budget=output_budget,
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
                                source_mode=source_mode,
                                cancel_event=cancel_event,
                            )
                        except InterruptedError:
                            result.canceled = True
                            result.error = "Cancelled."
                            return result
                        except OSError as exc:
                            result.error = f"Could not save output: {exc}"
                            return result
                        removed_out = list(removed) + _skipped_audio_labels(skipped_codecs)
                        result.success = True
                        result.output = published
                        result.method = "lossless"
                        result.removed = removed_out
                        result.verification = report
                        result.message = _removed_summary(removed_out) + (
                            " Lossless mode copies the audited video bitstream and re-encodes audio to fresh AAC; "
                            "use Deep clean to remove codec-internal video encoder strings too."
                        ) + _skipped_audio_note(skipped_codecs)
                        return result
                    fallback_reason = "Lossless remux could not be verified clean: " + "; ".join(report.issues)
                    break
                if note_missing_decoder(error, attempt_probe):
                    continue
                fallback_reason = f"Lossless remux failed: {error}"
                break
        except OSError as exc:
            result.error = f"Could not create temporary file: {exc}"
            return result
        finally:
            cleanup_workdir(workdir)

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
    published: Path | None = None
    report = None
    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                result.canceled = True
                result.error = "Cancelled."
                return result
            attempt_probe = current_probe()
            try:
                tmp_path = _fresh_temp_in(workdir, ".mp4")
            except OSError as exc:
                result.error = f"Could not create temporary file: {exc}"
                result.fallback_reason = fallback_reason
                return result
            args = _deep_transcode_args(source, tmp_path, attempt_probe, out_ext=".mp4")
            ok, canceled, error = _run_attempt(
                args, tmp_path, cancel_event, timeout=timeout, output_budget=output_budget
            )
            if canceled:
                result.canceled = True
                result.error = "Cancelled."
                return result
            if not ok:
                if note_missing_decoder(error, attempt_probe):
                    continue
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
                    source_mode=source_mode,
                    cancel_event=cancel_event,
                )
            except InterruptedError:
                result.canceled = True
                result.error = "Cancelled."
                return result
            except OSError as exc:
                result.error = f"Could not save output: {exc}"
                result.fallback_reason = fallback_reason
                return result
            break
    finally:
        cleanup_workdir(workdir)

    removed_out = list(removed) + _skipped_audio_labels(skipped_codecs)
    result.success = True
    result.output = published
    result.method = method
    result.removed = removed_out
    result.verification = report
    result.fallback_reason = fallback_reason
    result.message = _removed_summary(removed_out)
    if fallback_reason:
        result.message += " Lossless remux was not possible, so the video was re-encoded to MP4."
    result.message += _skipped_audio_note(skipped_codecs)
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
    output is metadata-cleaned and independently verified. Audio streams
    FFmpeg cannot decode are skipped and reported.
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
        _check_video_input_size(source)
        probe = run_ffprobe_json(source, cancel_event=cancel_event)
        _validate_probe(probe)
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
    output_budget = _output_budget_for(source)
    try:
        source_mode = stat.S_IMODE(source.stat().st_mode)
    except OSError:
        source_mode = None
    attempts: list[tuple[str, str]] = []
    if force_transcode:
        attempts.append(("force", "transcode"))
    else:
        attempts.append(("smart", ""))
        attempts.append(("fallback", "transcode-fallback"))

    blocked_codecs: set[str] = set()
    skipped_codecs: list[str] = []

    def current_probe() -> dict[str, Any]:
        nonlocal skipped_codecs
        attempt_probe, skipped_codecs = _filter_unsupported_audio(probe, blocked_codecs)
        return attempt_probe

    def note_missing_decoder(error: str, attempt_probe: dict[str, Any]) -> bool:
        nonlocal blocked_codecs
        missing = _missing_decoder_codecs(error)
        if not missing:
            return False
        audio_codecs = {
            str(stream.get("codec_name", "")).strip().lower()
            for stream in _audio_streams(attempt_probe)
        }
        relevant = missing & audio_codecs
        if not relevant:
            return False
        new_blocked = blocked_codecs | relevant
        if new_blocked == blocked_codecs:
            return False
        blocked_codecs = new_blocked
        return True

    for attempt_name, method in attempts:
        try:
            workdir = create_private_workdir(dest_dir)
        except OSError as exc:
            result.error = f"Could not create temporary work folder: {exc}"
            result.fallback_reason = fallback_reason
            return result
        try:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    result.canceled = True
                    result.error = "Cancelled."
                    return result
                attempt_probe = current_probe()
                try:
                    tmp_path = _fresh_temp_in(workdir, ".mp4")
                except OSError as exc:
                    result.error = f"Could not create temporary file: {exc}"
                    result.fallback_reason = fallback_reason
                    return result
                if attempt_name == "smart":
                    args, method = _smart_convert_args(source, tmp_path, attempt_probe)
                else:
                    args = _deep_transcode_args(source, tmp_path, attempt_probe, out_ext=".mp4")
                ok, canceled, error = _run_attempt(
                    args, tmp_path, cancel_event, timeout=timeout, output_budget=output_budget
                )
                if canceled:
                    result.canceled = True
                    result.error = "Cancelled."
                    return result
                if not ok:
                    if note_missing_decoder(error, attempt_probe):
                        continue
                    if attempt_name == "smart":
                        fallback_reason = f"Smart conversion failed: {error}"
                        break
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
                            source_mode=source_mode,
                            cancel_event=cancel_event,
                        )
                    except InterruptedError:
                        result.canceled = True
                        result.error = "Cancelled."
                        return result
                    except OSError as exc:
                        result.error = f"Could not save output: {exc}"
                        result.fallback_reason = fallback_reason
                        return result
                    removed_out = list(removed) + _skipped_audio_labels(skipped_codecs)
                    result.success = True
                    result.output = published
                    result.method = method
                    result.removed = removed_out
                    result.verification = report
                    result.fallback_reason = fallback_reason
                    result.message = _removed_summary(removed_out) + _skipped_audio_note(skipped_codecs)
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
                    break
                result.error = report.as_text()
                result.verification = report
                result.fallback_reason = fallback_reason
                return result
        finally:
            cleanup_workdir(workdir)

    result.error = "Conversion failed."
    return result
