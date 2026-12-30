"""Read-only structured metadata inspection and before/after diffing.

The inspector is intentionally bounded and defensive: it only reads metadata
headers/containers (never full pixel data except embedded thumbnail headers),
refuses oversized or non-regular files, treats every metadata value as
untrusted plain text, and performs no network calls. XMP is parsed with
bounded regular expressions rather than an XML parser.
"""

from __future__ import annotations

import html
import io
import math
import os
import re
import stat
import struct
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image

from .constants import JPEG_EXTENSIONS, RAW_EXTENSIONS, detect_kind
from .image_ops import (
    INSPECT_FAILED_LABEL,
    JPEG_STRUCTURAL_MARKERS,
    MAX_IMAGE_INPUT_BYTES,
    MAX_MULTIFRAME_PIXELS,
    PNG_KEEP_CHUNKS,
    TIFF_FORBIDDEN_TAGS,
    WEBP_KEEP_CHUNKS,
    ImageCleanError,
    _MAX_TEXT_CHUNKS,
    _MAX_TEXT_DECOMPRESSED,
    _MAX_TEXT_TOTAL_DECOMPRESSED,
    _is_canonical_adobe,
    _iter_iso_boxes,
    _iter_tiff_pages,
    _jpeg_component_count,
    _pillow_metadata_names,
    _png_text_keyword,
    _png_text_payload,
    _raw_metadata_names,
    parse_jpeg,
    parse_png,
    parse_webp,
)
from .models import MediaKind
from .tools import ToolError, run_ffprobe_json
from .video_ops import (
    ALLOWED_FORMAT_TAGS,
    GENERIC_HANDLER_NAMES,
    MAX_VIDEO_INPUT_BYTES,
    VideoCleanError,
    _MP4_CONTAINERS,
    _MP4_SAMPLE_CHILDREN,
    _MP4_STRUCTURAL_CHILDREN,
    _MP4_TOP_LEVEL_STRUCTURAL,
    _attached_pics,
    _box_size_type,
    _other_streams,
    _validate_probe,
)

# Display/collection limits (defense against hostile metadata bombs).
MAX_VALUE_CHARS = 300
MAX_FIELDS = 400
MAX_XMP_BYTES = 256 * 1024
MAX_THUMBNAIL_BYTES = 16 * 1024 * 1024
MAX_EXIF_IFD_ENTRIES = 512
MAX_EXIF_TOTAL_ENTRIES = 2048
MAX_EXIF_DEPTH = 4
MAX_MP4_SCAN_BOXES = 50000
MAX_MP4_SCAN_SECONDS = 5.0

CAT_GPS = "GPS location"
CAT_OWNER = "Owner & personal"
CAT_CAMERA = "Camera & device"
CAT_TIME = "Timestamps"
CAT_SOFTWARE = "Software"
CAT_TEXT = "Text & comments"
CAT_THUMB = "Embedded thumbnail"
CAT_XMP = "XMP"
CAT_RAW = "RAW/DNG"
CAT_OTHER = "Other metadata"

CATEGORY_ORDER = [
    CAT_GPS,
    CAT_OWNER,
    CAT_CAMERA,
    CAT_THUMB,
    CAT_XMP,
    CAT_TIME,
    CAT_SOFTWARE,
    CAT_TEXT,
    CAT_RAW,
    CAT_OTHER,
]


class InspectionError(RuntimeError):
    """A user-presentable metadata inspection error."""


@dataclass(frozen=True)
class GeoPoint:
    latitude: float
    longitude: float
    altitude: float | None = None
    source: str = ""

    def coordinates(self) -> str:
        return f"{self.latitude:.6f}, {self.longitude:.6f}"


@dataclass(frozen=True)
class MetadataField:
    key: str
    category: str
    label: str
    value: str


@dataclass
class MetadataReport:
    path: Path
    kind: MediaKind | None
    size: int = 0
    fields: list[MetadataField] = field(default_factory=list)
    gps: list[GeoPoint] = field(default_factory=list)
    error: str | None = None
    truncated: bool = False

    def get(self, key: str) -> MetadataField | None:
        for item in self.fields:
            if item.key == key:
                return item
        return None


@dataclass
class DiffRow:
    key: str
    category: str
    label: str
    before: str | None
    after: str | None
    status: str  # Removed | Remaining | Changed | Unchanged | Added | Present | Not verified


@dataclass
class MetadataComparison:
    source: Path
    output: Path | None
    before: MetadataReport | None
    after: MetadataReport | None
    rows: list[DiffRow] = field(default_factory=list)
    error: str | None = None
    output_requested: bool = False
    after_error: str | None = None

    @property
    def before_count(self) -> int:
        if self.before is None or self.before.error:
            return 0
        return len(self.before.fields)

    @property
    def after_count(self) -> int:
        if self.after is None or self.after.error:
            return 0
        return len(self.after.fields)

    @property
    def removed_count(self) -> int:
        return sum(1 for row in self.rows if row.status == "Removed")

    @property
    def remaining_count(self) -> int:
        return sum(1 for row in self.rows if row.after is not None)

    @property
    def added_count(self) -> int:
        return sum(1 for row in self.rows if row.status == "Added")

    def as_text(self) -> str:
        lines = ["TraceWiper metadata report", f"Source: {self.source}"]
        if self.output is not None:
            lines.append(f"Output: {self.output}")
        elif self.output_requested:
            lines.append("Output: (missing)")
        else:
            lines.append("Output: not cleaned yet")
        lines.append("")
        if self.error:
            lines.append(f"Warning: {self.error}")
            lines.append("")
        if self.before is not None:
            if self.before.error:
                lines.append(f"Before: inspection failed ({self.before.error})")
            else:
                lines.append(f"Before: {len(self.before.fields)} metadata field(s)")
            for point in self.before.gps:
                lines.append(f"  GPS: {point.latitude:.6f}, {point.longitude:.6f}" + (
                    f", altitude {point.altitude:.1f} m" if point.altitude is not None else ""
                ))
        if self.after is not None:
            if self.after.error:
                lines.append(f"After: inspection failed ({self.after.error})")
            else:
                lines.append(f"After: {len(self.after.fields)} metadata field(s)")
        if self.output_requested and not self.error:
            lines.append(
                f"Removed: {self.removed_count}  |  Remaining: {self.remaining_count}  |  Added: {self.added_count}"
            )
        if self.rows:
            lines.append("")
            for row in self.rows:
                before = row.before if row.before is not None else "—"
                after = row.after if row.after is not None else "—"
                lines.append(f"[{row.status}] {row.category} / {row.label}")
                lines.append(f"  Before: {before}")
                lines.append(f"  After:  {after}")
        elif self.before is not None and not self.before.error and not self.before.fields:
            lines.append("")
            lines.append("No embedded metadata fields were found.")
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Sanitization and small helpers
# ---------------------------------------------------------------------------


def _clean_value(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray, memoryview)):
        text = bytes(value).decode("utf-8", "replace")
    else:
        text = str(value)
    text = text.replace("\x00", " ")
    text = "".join(" " if (ord(ch) < 32 or ord(ch) == 127) else ch for ch in text)
    text = " ".join(text.split())
    if len(text) > MAX_VALUE_CHARS:
        return text[: MAX_VALUE_CHARS - 1] + "…"
    return text


def _safe_number(value: object) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return _clean_value(value)
    if not math.isfinite(number):
        return "-"
    if number == int(number):
        return str(int(number))
    return f"{number:.6g}"


def _category_rank(category: str) -> int:
    try:
        return CATEGORY_ORDER.index(category)
    except ValueError:
        return len(CATEGORY_ORDER)


class _Collector:
    def __init__(self) -> None:
        self.fields: list[MetadataField] = []
        self.gps: list[GeoPoint] = []
        self.truncated = False
        self.inspection_failed = False
        self._seen: dict[str, tuple[str, str, str]] = {}
        self._gps_seen: set[tuple[float, float, float | None]] = set()

    def add(self, key: str, category: str, label: str, value: object) -> None:
        key_text = _clean_value(key)[:160] or "metadata"
        category_text = _clean_value(category)[:60] or CAT_OTHER
        label_text = _clean_value(label)[:160] or "Metadata"
        text = _clean_value(value)
        if not text:
            text = "(empty)"
        if len(self.fields) >= MAX_FIELDS:
            self.truncated = True
            return
        unique = key_text
        counter = 2
        while unique in self._seen:
            existing = self._seen[unique]
            if existing == (category_text, label_text, text):
                return
            unique = f"{key_text}#{counter}"
            counter += 1
        self._seen[unique] = (category_text, label_text, text)
        self.fields.append(MetadataField(key=unique, category=category_text, label=label_text, value=text))

    def add_block(self, label: str, category: str = CAT_OTHER, details: object = "present", *, key: str | None = None) -> None:
        self.add(key or f"block:{label.lower()}", category, label, details)

    def add_gps(self, latitude: float, longitude: float, altitude: float | None = None, source: str = "") -> None:
        source = _clean_value(source)[:120]
        if not (math.isfinite(latitude) and math.isfinite(longitude)):
            return
        if not (-90.0 <= latitude <= 90.0 and -180.0 <= longitude <= 180.0):
            return
        if altitude is not None and not math.isfinite(altitude):
            altitude = None
        key = (round(latitude, 6), round(longitude, 6), None if altitude is None else round(altitude, 1))
        if key in self._gps_seen:
            return
        self._gps_seen.add(key)
        self.gps.append(GeoPoint(latitude=latitude, longitude=longitude, altitude=altitude, source=source))


def _read_file_nofollow(path: Path, limit: int, *, cancel_event: threading.Event | None = None) -> tuple[bytes, os.stat_result]:
    fd: int | None = None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise InspectionError("Not a regular file.")
        if st.st_size > limit:
            raise InspectionError(
                f"Image is too large to inspect (limit: {limit // (1024 * 1024)} MB compressed input)."
            )
        chunks: list[bytes] = []
        total = 0
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("Cancelled.")
            chunk = os.read(fd, min(1024 * 1024, limit + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > limit:
                raise InspectionError(
                    f"Image is too large to inspect (limit: {limit // (1024 * 1024)} MB compressed input)."
                )
        return b"".join(chunks), st
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# GPS parsing
# ---------------------------------------------------------------------------


def _format_dms(values: list[float], ref: str = "") -> str:
    if not values:
        return ""
    deg = values[0]
    minutes = values[1] if len(values) > 1 else 0.0
    seconds = values[2] if len(values) > 2 else 0.0
    suffix = f" {ref}" if ref else ""
    return f"{deg:g}° {minutes:g}' {seconds:.2f}\"{suffix}"


def _dms_to_decimal(values: list[float], ref: str = "") -> float | None:
    if not values or len(values) > 3:
        return None
    if any(not math.isfinite(v) for v in values):
        return None
    deg = abs(values[0])
    minutes = abs(values[1]) if len(values) > 1 else 0.0
    seconds = abs(values[2]) if len(values) > 2 else 0.0
    if minutes >= 60.0 or seconds >= 60.0:
        return None
    decimal = deg + minutes / 60.0 + seconds / 3600.0
    ref_upper = (ref or "").strip().upper()
    if values[0] < 0 or ref_upper in ("S", "W"):
        decimal = -decimal
    return decimal


_ISO6709_RE = re.compile(
    r"^\s*([+-]\d{1,3}(?:\.\d+)?)([+-]\d{1,3}(?:\.\d+)?)(?:([+-]\d{1,4}(?:\.\d+)?))?/?\s*$"
)


def _parse_iso6709(value: str) -> tuple[float, float, float | None] | None:
    match = _ISO6709_RE.match(str(value))
    if not match:
        return None
    try:
        lat = float(match.group(1))
        lon = float(match.group(2))
        alt = float(match.group(3)) if match.group(3) else None
    except ValueError:
        return None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None
    return lat, lon, alt


_XMP_COORD_RE = re.compile(
    r"^\s*([+-]?(?:\d+(?:[.,]\d+)?|[.,]\d+)(?:\s*[,\s]\s*\d+(?:\.\d+)?){0,2})\s*([NSEW])?\s*$",
    re.IGNORECASE,
)


def _parse_xmp_coord(value: str, *, latitude: bool) -> float | None:
    match = _XMP_COORD_RE.match(str(value).strip())
    if not match:
        return None
    number_part = match.group(1)
    hemisphere = (match.group(2) or "").upper()
    tokens = [token for token in re.split(r"[,\s]+", number_part.strip()) if token]
    if not tokens or len(tokens) > 3:
        return None
    try:
        numbers = [abs(float(token.replace(",", "."))) for token in tokens]
    except ValueError:
        return None
    if not numbers or any(not math.isfinite(n) for n in numbers):
        return None
    if len(numbers) > 1 and numbers[1] >= 60.0:
        return None
    if len(numbers) > 2 and numbers[2] >= 60.0:
        return None
    decimal = numbers[0]
    if len(numbers) > 1:
        decimal += numbers[1] / 60.0
    if len(numbers) > 2:
        decimal += numbers[2] / 3600.0
    if number_part.strip().startswith("-") or hemisphere in ("S", "W"):
        decimal = -decimal
    if latitude and not (-90.0 <= decimal <= 90.0):
        return None
    if not latitude and not (-180.0 <= decimal <= 180.0):
        return None
    if hemisphere:
        if latitude and hemisphere not in ("N", "S"):
            return None
        if not latitude and hemisphere not in ("E", "W"):
            return None
    return decimal


# ---------------------------------------------------------------------------
# EXIF / TIFF parser (bounded, independent of Pillow's EXIF parser)
# ---------------------------------------------------------------------------


class _ExifError(Exception):
    pass


_TYPE_SIZES = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8, 13: 4}

_EXIF_TEXT_TAGS: dict[int, tuple[str, str, str]] = {
    0x010F: ("Make", CAT_CAMERA, "Camera make"),
    0x0110: ("Model", CAT_CAMERA, "Camera model"),
    0x0131: ("Software", CAT_SOFTWARE, "Software"),
    0x0132: ("DateTime", CAT_TIME, "File change date/time"),
    0x013B: ("Artist", CAT_OWNER, "Artist / author"),
    0x013C: ("HostComputer", CAT_SOFTWARE, "Host computer"),
    0x8298: ("Copyright", CAT_OWNER, "Copyright"),
    0x010E: ("ImageDescription", CAT_TEXT, "Image description"),
    0x9003: ("DateTimeOriginal", CAT_TIME, "Date/time original"),
    0x9004: ("DateTimeDigitized", CAT_TIME, "Date/time digitized"),
    0x9290: ("SubSecTime", CAT_TIME, "Sub-second time"),
    0x9291: ("SubSecTimeOriginal", CAT_TIME, "Sub-second original time"),
    0x9292: ("SubSecTimeDigitized", CAT_TIME, "Sub-second digitized time"),
    0x9010: ("OffsetTime", CAT_TIME, "Time zone offset"),
    0x9011: ("OffsetTimeOriginal", CAT_TIME, "Original time zone offset"),
    0x9012: ("OffsetTimeDigitized", CAT_TIME, "Digitized time zone offset"),
    0xA430: ("CameraOwnerName", CAT_OWNER, "Camera owner"),
    0xA431: ("BodySerialNumber", CAT_CAMERA, "Camera body serial"),
    0xA433: ("LensMake", CAT_CAMERA, "Lens make"),
    0xA434: ("LensModel", CAT_CAMERA, "Lens model"),
    0xA435: ("LensSerialNumber", CAT_CAMERA, "Lens serial"),
    0xA420: ("ImageUniqueID", CAT_CAMERA, "Image unique ID"),
    0xA432: ("LensInfo", CAT_CAMERA, "Lens specification"),
}

_XP_TAGS = {
    0x9C9B: ("XPTitle", CAT_TEXT, "Windows title"),
    0x9C9C: ("XPComment", CAT_TEXT, "Windows comment"),
    0x9C9D: ("XPAuthor", CAT_OWNER, "Windows author"),
    0x9C9E: ("XPKeywords", CAT_TEXT, "Windows keywords"),
    0x9C9F: ("XPSubject", CAT_TEXT, "Windows subject"),
}

_GPS_TAGS: dict[int, tuple[str, str]] = {
    1: ("GPSLatitudeRef", "GPS latitude reference"),
    2: ("GPSLatitude", "GPS latitude"),
    3: ("GPSLongitudeRef", "GPS longitude reference"),
    4: ("GPSLongitude", "GPS longitude"),
    5: ("GPSAltitudeRef", "GPS altitude reference"),
    6: ("GPSAltitude", "GPS altitude"),
    7: ("GPSTimeStamp", "GPS time (UTC)"),
    8: ("GPSSatellites", "GPS satellites"),
    9: ("GPSStatus", "GPS status"),
    10: ("GPSMeasureMode", "GPS measure mode"),
    11: ("GPSDOP", "GPS dilution of precision"),
    12: ("GPSSpeedRef", "GPS speed unit"),
    13: ("GPSSpeed", "GPS speed"),
    14: ("GPSTrackRef", "GPS track reference"),
    15: ("GPSTrack", "GPS track"),
    16: ("GPSImgDirectionRef", "GPS image direction reference"),
    17: ("GPSImgDirection", "GPS image direction"),
    18: ("GPSMapDatum", "GPS map datum"),
    19: ("GPSDestLatitudeRef", "GPS destination latitude reference"),
    20: ("GPSDestLatitude", "GPS destination latitude"),
    21: ("GPSDestLongitudeRef", "GPS destination longitude reference"),
    22: ("GPSDestLongitude", "GPS destination longitude"),
    23: ("GPSDestBearingRef", "GPS destination bearing reference"),
    24: ("GPSDestBearing", "GPS destination bearing"),
    25: ("GPSDestDistanceRef", "GPS destination distance unit"),
    26: ("GPSDestDistance", "GPS destination distance"),
    27: ("GPSProcessingMethod", "GPS processing method"),
    28: ("GPSAreaInformation", "GPS area information"),
    29: ("GPSDateStamp", "GPS date (UTC)"),
    30: ("GPSDifferential", "GPS differential correction"),
    31: ("GPSHPositioningError", "GPS horizontal positioning error"),
}


class _TiffReader:
    def __init__(self, data: bytes) -> None:
        if data.startswith(b"Exif\x00\x00"):
            data = data[6:]
        if len(data) < 8:
            raise _ExifError("truncated EXIF header")
        if data[:2] == b"II":
            self.endian = "<"
        elif data[:2] == b"MM":
            self.endian = ">"
        else:
            raise _ExifError("invalid EXIF byte order")
        if struct.unpack(self.endian + "H", data[2:4])[0] != 42:
            raise _ExifError("invalid EXIF magic")
        self.data = data
        self.ifd0 = struct.unpack(self.endian + "I", data[4:8])[0]
        self.entries_read = 0
        self.visited: set[int] = set()

    def read_ifd(self, offset: int, depth: int = 0) -> tuple[list[tuple[int, int, int, bytes]], int]:
        if depth > MAX_EXIF_DEPTH:
            raise _ExifError("EXIF IFD nesting too deep")
        if offset <= 0 or offset >= len(self.data) or offset in self.visited:
            raise _ExifError("invalid or cyclic EXIF IFD offset")
        self.visited.add(offset)
        if offset + 2 > len(self.data):
            raise _ExifError("truncated EXIF IFD")
        count = struct.unpack(self.endian + "H", self.data[offset : offset + 2])[0]
        if count > MAX_EXIF_IFD_ENTRIES:
            raise _ExifError("EXIF IFD entry limit exceeded")
        entries: list[tuple[int, int, int, bytes]] = []
        pos = offset + 2
        for _ in range(count):
            if pos + 12 > len(self.data):
                raise _ExifError("truncated EXIF entry")
            self.entries_read += 1
            if self.entries_read > MAX_EXIF_TOTAL_ENTRIES:
                raise _ExifError("EXIF total entry limit exceeded")
            tag, typ, cnt = struct.unpack(self.endian + "HHI", self.data[pos : pos + 8])
            entries.append((tag, typ, cnt, self.data[pos + 8 : pos + 12]))
            pos += 12
        next_offset = 0
        if pos + 4 <= len(self.data):
            next_offset = struct.unpack(self.endian + "I", self.data[pos : pos + 4])[0]
        return entries, next_offset

    def value_bounds(self, typ: int, count: int, raw4: bytes, max_count: int = 4096) -> tuple[int, int, int]:
        if typ not in _TYPE_SIZES:
            raise _ExifError("invalid EXIF field type")
        if count > max_count:
            raise _ExifError("EXIF field count limit exceeded")
        total = count * _TYPE_SIZES[typ]
        if total <= 4:
            return 0, total, 0
        offset = struct.unpack(self.endian + "I", raw4)[0]
        if offset + total > len(self.data):
            raise _ExifError("EXIF field offset out of bounds")
        return offset, total, offset

    def raw_value(self, typ: int, count: int, raw4: bytes, *, max_count: int = 4096, max_bytes: int = 1024) -> bytes:
        inline_start, total, file_offset = self.value_bounds(typ, count, raw4, max_count=max_count)
        if total <= 4:
            return raw4[:total]
        return self.data[file_offset : file_offset + min(total, max_bytes)]

    def text_value(self, typ: int, count: int, raw4: bytes, *, max_count: int = 4096) -> str:
        raw = self.raw_value(typ, count, raw4, max_count=max_count)
        raw = raw.split(b"\x00", 1)[0]
        return raw.decode("utf-8", "replace").strip()

    def ints_value(self, typ: int, count: int, raw4: bytes, *, max_count: int = 64) -> list[int]:
        raw = self.raw_value(typ, count, raw4, max_count=max_count, max_bytes=max_count * 8)
        if typ in (1, 6, 7):
            fmt = "B" if typ == 1 else "b"
            return list(struct.unpack(self.endian + f"{count}{fmt}", raw[:count]))
        if typ == 3:
            return list(struct.unpack(self.endian + f"{count}H", raw[: 2 * count]))
        if typ == 8:
            return list(struct.unpack(self.endian + f"{count}h", raw[: 2 * count]))
        if typ == 4:
            return list(struct.unpack(self.endian + f"{count}I", raw[: 4 * count]))
        if typ == 9:
            return list(struct.unpack(self.endian + f"{count}i", raw[: 4 * count]))
        if typ == 13:
            return list(struct.unpack(self.endian + f"{count}I", raw[: 4 * count]))
        raise _ExifError("not an integer EXIF field")

    def rationals_value(self, typ: int, count: int, raw4: bytes, *, max_count: int = 16) -> list[float]:
        raw = self.raw_value(typ, count, raw4, max_count=max_count, max_bytes=max_count * 8)
        result: list[float] = []
        signed = typ == 10
        for index in range(count):
            num, den = struct.unpack(self.endian + ("ii" if signed else "II"), raw[index * 8 : index * 8 + 8])
            if den == 0:
                result.append(0.0)
            else:
                result.append(num / den)
        return result


def _decode_undefined_text(raw: bytes, endian: str) -> str:
    if raw.startswith(b"ASCII\x00\x00\x00"):
        return raw[8:].decode("utf-8", "replace").strip("\x00 ")
    if raw.startswith(b"UNICODE\x00"):
        return raw[8:].decode("utf-16-le" if endian == "<" else "utf-16-be", "replace").strip("\x00 ")
    if raw.startswith(b"\x00" * 8):
        return raw[8:].decode("utf-8", "replace").strip("\x00 ")
    return raw.decode("utf-8", "replace").strip("\x00 ")


def _format_numbers(values: list[float]) -> str:
    return ", ".join(_safe_number(v) for v in values)


def _inspect_exif_tiff(
    tiff: bytes,
    collector: _Collector,
    *,
    source_list: list[GeoPoint] | None = None,
) -> None:
    reader = _TiffReader(tiff)
    ifd0_entries, next_ifd = reader.read_ifd(reader.ifd0, 0)
    seen_tags: set[int] = set()

    def read_known(entries: list[tuple[int, int, int, bytes]], current_depth: int) -> None:
        pointers: list[tuple[int, int]] = []
        for tag, typ, count, raw4 in entries:
            if tag in (0x8769, 0x8825, 0xA005):
                if typ in (4, 13) and count >= 1:
                    try:
                        value = reader.ints_value(typ, 1, raw4, max_count=1)[0]
                    except _ExifError:
                        continue
                    if value:
                        pointers.append((tag, value))
                continue
            if tag == 0x0112:
                try:
                    value = reader.ints_value(typ, count, raw4, max_count=1)[0]
                except _ExifError:
                    value = None
                if value is not None and tag not in seen_tags:
                    seen_tags.add(tag)
                    collector.add("exif:Orientation", CAT_OTHER, "Orientation", value)
                continue
            if tag == 0x927C:
                try:
                    _offset, total, _fo = reader.value_bounds(typ, count, raw4)
                except _ExifError:
                    total = 0
                if tag not in seen_tags:
                    seen_tags.add(tag)
                    collector.add(
                        "exif:MakerNote",
                        CAT_CAMERA,
                        "MakerNote (vendor metadata)",
                        f"{total} bytes" if total else "present",
                    )
                continue
            if tag == 0x9286:
                if tag not in seen_tags:
                    seen_tags.add(tag)
                    raw = reader.raw_value(typ, count, raw4, max_count=4096)
                    collector.add(
                        "exif:UserComment",
                        CAT_TEXT,
                        "User comment",
                        _decode_undefined_text(raw, reader.endian),
                    )
                continue
            if tag in _EXIF_TEXT_TAGS:
                name, category, label = _EXIF_TEXT_TAGS[tag]
                if typ in (5, 10):
                    try:
                        vals = reader.rationals_value(typ, count, raw4)
                        text = _format_numbers(vals)
                    except _ExifError:
                        text = "(could not decode)"
                else:
                    text = reader.text_value(typ, count, raw4)
                key = f"exif:{name}"
                if tag not in seen_tags:
                    seen_tags.add(tag)
                    collector.add(key, category, label, text)
                continue
            if tag in _XP_TAGS:
                name, category, label = _XP_TAGS[tag]
                raw = reader.raw_value(typ, count, raw4, max_count=4096, max_bytes=2048)
                try:
                    text = raw.decode("utf-16-le", "replace").strip("\x00 ")
                except Exception:
                    text = ""
                if tag not in seen_tags:
                    seen_tags.add(tag)
                    collector.add(f"exif:{name}", category, label, text)
        for tag, offset in pointers:
            if tag == 0x8825:
                try:
                    gps_entries, _ = reader.read_ifd(offset, current_depth + 1)
                    read_gps(gps_entries)
                except _ExifError:
                    collector.add("exif:GPS", CAT_GPS, "GPS block", "present but could not parse")
            elif tag == 0x8769:
                try:
                    exif_entries, _ = reader.read_ifd(offset, current_depth + 1)
                    read_known(exif_entries, current_depth + 1)
                except _ExifError:
                    collector.add("exif:ExifIFD", CAT_OTHER, "EXIF sub-IFD", "present but could not parse")
            else:
                # Interoperability IFD: not personal by itself; bounded walk for safety.
                try:
                    reader.read_ifd(offset, current_depth + 1)
                except _ExifError:
                    pass

    def read_gps(entries: list[tuple[int, int, int, bytes]]) -> None:
        values: dict[int, object] = {}
        raw_refs: dict[int, str] = {}
        for tag, typ, count, raw4 in entries:
            if tag in (1, 3, 5, 9, 10, 12, 14, 16, 18, 23, 25, 29, 30):
                if typ in (2, 7):
                    text = (
                        _decode_undefined_text(reader.raw_value(typ, count, raw4), reader.endian)
                        if typ == 7
                        else reader.text_value(typ, count, raw4)
                    )
                else:
                    try:
                        text = str(reader.ints_value(typ, count, raw4, max_count=1)[0])
                    except _ExifError:
                        text = ""
                values[tag] = text
                continue
            if tag in (2, 4, 20, 22):
                try:
                    vals = reader.rationals_value(typ, count, raw4)
                except _ExifError:
                    vals = []
                values[tag] = vals
                continue
            if tag in (6, 7, 11, 13, 15, 17, 24, 26, 31):
                if tag == 7:
                    try:
                        vals = reader.rationals_value(typ, count, raw4)
                        text = _format_numbers(vals)
                    except _ExifError:
                        text = ""
                elif typ in (5, 10):
                    try:
                        vals = reader.rationals_value(typ, count, raw4)
                        text = _format_numbers(vals)
                    except _ExifError:
                        text = ""
                else:
                    try:
                        text = _format_numbers([float(v) for v in reader.ints_value(typ, count, raw4)])
                    except _ExifError:
                        text = ""
                values[tag] = text
                continue
            if tag in (27, 28):
                raw = reader.raw_value(typ, count, raw4, max_count=4096)
                values[tag] = _decode_undefined_text(raw, reader.endian)
                continue
            # Unknown GPS tag: note presence only.
            values.setdefault(tag, "present")

        lat_ref = str(values.get(1, "")).strip()
        lon_ref = str(values.get(3, "")).strip()
        lat_values = values.get(2) if isinstance(values.get(2), list) else []
        lon_values = values.get(4) if isinstance(values.get(4), list) else []
        lat_decimal = _dms_to_decimal(lat_values, lat_ref) if lat_values else None
        lon_decimal = _dms_to_decimal(lon_values, lon_ref) if lon_values else None
        altitude: float | None = None
        if isinstance(values.get(6), str):
            try:
                alt_num = float(values[6].split(",")[0])
            except (ValueError, IndexError):
                alt_num = None
            if alt_num is not None and math.isfinite(alt_num):
                altitude = alt_num
                if str(values.get(5, "")).strip() in ("1", "below"):
                    altitude = -altitude

        for tag, value in sorted(values.items()):
            if tag not in _GPS_TAGS:
                continue
            name, label = _GPS_TAGS[tag]
            if tag == 2 and lat_values:
                display = _format_dms(lat_values, lat_ref) + (f" ({lat_decimal:.6f})" if lat_decimal is not None else "")
            elif tag == 4 and lon_values:
                display = _format_dms(lon_values, lon_ref) + (f" ({lon_decimal:.6f})" if lon_decimal is not None else "")
            elif tag == 6 and altitude is not None:
                display = f"{altitude:g} m"
            elif isinstance(value, list):
                display = _format_dms(value) if tag in (20, 22) else _format_numbers(value)
            else:
                display = str(value)
            collector.add(f"exif:{name}", CAT_GPS, label, display)
        if lat_decimal is not None and lon_decimal is not None:
            collector.add_gps(lat_decimal, lon_decimal, altitude, "EXIF GPS")
        elif lat_decimal is not None:
            # Incomplete coordinates are still reported as a field, just not plotted.
            collector.add("exif:GPSIncomplete", CAT_GPS, "GPS coordinates", "incomplete latitude/longitude pair")

    read_known(ifd0_entries, 0)

    # IFD1 is the embedded thumbnail directory.
    if next_ifd:
        try:
            ifd1_entries, _ = reader.read_ifd(next_ifd, 1)
            thumb_offset = None
            thumb_length = None
            for tag, typ, count, raw4 in ifd1_entries:
                if tag in (0x0201, 0x0202) and typ in (4, 13):
                    try:
                        value = reader.ints_value(typ, 1, raw4, max_count=1)[0]
                    except _ExifError:
                        continue
                    if tag == 0x0201:
                        thumb_offset = value
                    else:
                        thumb_length = value
            if thumb_offset is not None and thumb_length:
                if (
                    0 < thumb_length <= MAX_THUMBNAIL_BYTES
                    and thumb_offset + thumb_length <= len(reader.data)
                ):
                    blob = reader.data[thumb_offset : thumb_offset + thumb_length]
                    detail = f"{thumb_length} bytes"
                    try:
                        with Image.open(io.BytesIO(blob)) as thumb:
                            width, height = thumb.size
                            if width > 0 and height > 0 and width * height <= MAX_MULTIFRAME_PIXELS:
                                fmt = thumb.format or "image"
                                detail = f"{fmt} {width}×{height}, {thumb_length} bytes"
                    except Exception:
                        pass
                    collector.add("exif:Thumbnail", CAT_THUMB, "EXIF embedded thumbnail", detail)
                else:
                    collector.add(
                        "exif:Thumbnail",
                        CAT_THUMB,
                        "EXIF embedded thumbnail",
                        f"declared ({thumb_length} bytes, out of bounds or over limit)",
                    )
        except _ExifError:
            collector.add("exif:IFD1", CAT_THUMB, "EXIF thumbnail directory", "malformed or unreadable")


def _inspect_exif_block(blob: bytes, collector: _Collector, *, label: str = "EXIF block") -> None:
    try:
        _inspect_exif_tiff(blob, collector)
    except (_ExifError, struct.error, IndexError, ValueError):
        collector.add("exif:parse-error", CAT_OTHER, f"{label} (unparseable)", f"{len(blob)} bytes")


# ---------------------------------------------------------------------------
# XMP extraction (regex only, no XML parser / no entity expansion)
# ---------------------------------------------------------------------------

_XMP_PROPERTIES: dict[str, tuple[str, str]] = {
    "exif:GPSLatitude": (CAT_GPS, "GPS latitude (XMP)"),
    "exif:GPSLongitude": (CAT_GPS, "GPS longitude (XMP)"),
    "exif:GPSAltitude": (CAT_GPS, "GPS altitude (XMP)"),
    "exif:GPSLatitudeRef": (CAT_GPS, "GPS latitude reference (XMP)"),
    "exif:GPSLongitudeRef": (CAT_GPS, "GPS longitude reference (XMP)"),
    "photoshop:City": (CAT_GPS, "City (XMP)"),
    "photoshop:State": (CAT_GPS, "State/province (XMP)"),
    "photoshop:Country": (CAT_GPS, "Country (XMP)"),
    "photoshop:Location": (CAT_GPS, "Location (XMP)"),
    "Iptc4xmpCore:Location": (CAT_GPS, "Location (XMP)"),
    "xmpDM:shotLocation": (CAT_GPS, "Shot location (XMP)"),
    "dc:creator": (CAT_OWNER, "Creator (XMP)"),
    "dc:rights": (CAT_OWNER, "Rights (XMP)"),
    "dc:publisher": (CAT_OWNER, "Publisher (XMP)"),
    "dc:contributor": (CAT_OWNER, "Contributor (XMP)"),
    "photoshop:Credit": (CAT_OWNER, "Credit (XMP)"),
    "photoshop:Source": (CAT_OWNER, "Source (XMP)"),
    "photoshop:CreditLine": (CAT_OWNER, "Credit line (XMP)"),
    "photoshop:AuthorsPosition": (CAT_OWNER, "Author position (XMP)"),
    "photoshop:CaptionWriter": (CAT_OWNER, "Caption writer (XMP)"),
    "mwg-rs:Name": (CAT_OWNER, "Face/region name (XMP)"),
    "Microsoft:FaceRegions": (CAT_OWNER, "Face regions (XMP)"),
    "Picasa:FaceTags": (CAT_OWNER, "Face tags (XMP)"),
    "xmp:CreatorTool": (CAT_SOFTWARE, "Creator tool (XMP)"),
    "xmp:CreateDate": (CAT_TIME, "Creation date (XMP)"),
    "xmp:ModifyDate": (CAT_TIME, "Modification date (XMP)"),
    "xmp:MetadataDate": (CAT_TIME, "Metadata date (XMP)"),
    "xmpDM:shotDate": (CAT_TIME, "Shot date (XMP)"),
    "xmpDM:timecode": (CAT_TIME, "Timecode (XMP)"),
    "photoshop:Headline": (CAT_TEXT, "Headline (XMP)"),
    "photoshop:Instructions": (CAT_TEXT, "Instructions (XMP)"),
    "photoshop:DocumentAncestors": (CAT_TEXT, "Document ancestors (XMP)"),
    "photoshop:TextLayers": (CAT_TEXT, "Text layers (XMP)"),
    "dc:description": (CAT_TEXT, "Description (XMP)"),
    "dc:subject": (CAT_TEXT, "Keywords/subjects (XMP)"),
    "dc:title": (CAT_TEXT, "Title (XMP)"),
    "dc:identifier": (CAT_TEXT, "Identifier (XMP)"),
    "xmpDM:cameraModel": (CAT_CAMERA, "Camera model (XMP)"),
    "xmpDM:cameraMove": (CAT_CAMERA, "Camera movement (XMP)"),
    "xmpDM:cameraAngle": (CAT_CAMERA, "Camera angle (XMP)"),
    "xmpDM:scene": (CAT_TEXT, "Scene (XMP)"),
    "xmpDM:take": (CAT_TEXT, "Take (XMP)"),
    "xmpDM:tapeName": (CAT_TEXT, "Tape name (XMP)"),
    "xmpDM:logComment": (CAT_TEXT, "Log comment (XMP)"),
    "xmpMM:DocumentID": (CAT_XMP, "Document ID (XMP)"),
    "xmpMM:InstanceID": (CAT_XMP, "Instance ID (XMP)"),
    "xmpMM:OriginalDocumentID": (CAT_XMP, "Original document ID (XMP)"),
    "xmpMM:DerivedFrom": (CAT_XMP, "Derived from (XMP)"),
    "xmpMM:History": (CAT_XMP, "Edit history (XMP)"),
    "xmp:Label": (CAT_XMP, "Label (XMP)"),
    "xmp:Rating": (CAT_XMP, "Rating (XMP)"),
    "xmp:Creator": (CAT_XMP, "Creator field (XMP)"),
    "xmpRights:WebStatement": (CAT_XMP, "Rights web statement (XMP)"),
    "xmpRights:Marked": (CAT_XMP, "Rights marked flag (XMP)"),
}


def _xmp_values(text: str, prop: str) -> list[str]:
    values: list[str] = []
    escaped = re.escape(prop)
    try:
        attr_re = re.compile(
            r"(?<![A-Za-z0-9_:-])" + escaped + r"\s*=\s*(?:\"([^\"]{0,300})\"|'([^']{0,300})')",
            re.IGNORECASE,
        )
        for match in attr_re.finditer(text):
            value = match.group(1) if match.group(1) is not None else (match.group(2) or "")
            values.append(value)
            if len(values) >= 3:
                break
        if len(values) < 3:
            elem_re = re.compile(
                r"<" + escaped + r"(?:\s[^>]*)?>([^<]{0,300})</" + escaped + r"\s*>",
                re.IGNORECASE,
            )
            for match in elem_re.finditer(text):
                values.append(match.group(1))
                if len(values) >= 3:
                    break
        if len(values) < 3:
            container = re.search(
                r"<" + escaped + r"(?:\s[^>]*)?>(.{0,4000}?)</" + escaped + r"\s*>",
                text,
                re.IGNORECASE | re.DOTALL,
            )
            if container:
                for match in re.finditer(
                    r"<rdf:li(?:\s[^>]*)?>([^<]{0,300})</rdf:li>",
                    container.group(1),
                    re.IGNORECASE,
                ):
                    values.append(match.group(1))
                    if len(values) >= 3:
                        break
    except Exception:
        return values
    return [html.unescape(value).strip() for value in values]


def _inspect_xmp(blob: bytes | str, collector: _Collector, *, block_label: str = "XMP block") -> None:
    if isinstance(blob, str):
        raw_bytes = blob.encode("utf-8", "replace")
    else:
        raw_bytes = bytes(blob)
    size = len(raw_bytes)
    textual = raw_bytes[:MAX_XMP_BYTES].decode("utf-8", "replace").lstrip("\ufeff")
    detail = f"{size} bytes"
    if size > MAX_XMP_BYTES:
        detail += f" (properties read from first {MAX_XMP_BYTES // 1024} KB)"
    collector.add("xmp:block", CAT_XMP, block_label, detail)

    extracted: dict[str, str] = {}
    for prop, (category, label) in _XMP_PROPERTIES.items():
        for value in _xmp_values(textual, prop):
            if not value:
                continue
            collector.add(f"xmp:{prop.lower()}", category, label, value)
            extracted.setdefault(prop, value)

    lat_text = extracted.get("exif:GPSLatitude")
    lon_text = extracted.get("exif:GPSLongitude")
    if lat_text and lon_text:
        lat = _parse_xmp_coord(lat_text, latitude=True)
        lon = _parse_xmp_coord(lon_text, latitude=False)
        altitude = None
        alt_text = extracted.get("exif:GPSAltitude")
        if alt_text:
            match = re.match(r"^\s*([+-]?\d+(?:[.,]\d+)?)", alt_text)
            if match:
                try:
                    altitude = float(match.group(1).replace(",", "."))
                except ValueError:
                    altitude = None
        if lat is not None and lon is not None:
            collector.add_gps(lat, lon, altitude, "XMP GPS")


# ---------------------------------------------------------------------------
# Image inspectors
# ---------------------------------------------------------------------------


def _pillow_exif_bytes(im: Image.Image) -> bytes:
    info = im.info
    exif_blob = info.get("exif")
    if isinstance(exif_blob, (bytes, bytearray)) and exif_blob:
        return bytes(exif_blob)
    try:
        exif = im.getexif()
        if len(exif):
            raw = exif.tobytes()
            if isinstance(raw, (bytes, bytearray)) and raw:
                return bytes(raw)
    except Exception:
        pass
    return b""


def _inspect_pillow_gps_dict(gps: dict, collector: _Collector) -> None:
    try:
        lat_vals = gps.get(2)
        lon_vals = gps.get(4)
        lat_ref = str(gps.get(1, ""))
        lon_ref = str(gps.get(3, ""))
        if isinstance(lat_vals, (tuple, list)) and isinstance(lon_vals, (tuple, list)):
            lat_list = [float(v) for v in lat_vals]
            lon_list = [float(v) for v in lon_vals]
            lat = _dms_to_decimal(lat_list, lat_ref)
            lon = _dms_to_decimal(lon_list, lon_ref)
            if lat is not None and lon is not None:
                altitude = None
                try:
                    alt_vals = gps.get(6)
                    if isinstance(alt_vals, (tuple, list)) and alt_vals:
                        altitude = float(alt_vals[0])
                    elif isinstance(alt_vals, (int, float)):
                        altitude = float(alt_vals)
                    if altitude is not None and str(gps.get(5, "0")).strip() in ("1", "b'\\x01'"):
                        altitude = -altitude
                except Exception:
                    altitude = None
                collector.add("exif:GPSLatitude", CAT_GPS, "GPS latitude", _format_dms(lat_list, lat_ref))
                collector.add("exif:GPSLongitude", CAT_GPS, "GPS longitude", _format_dms(lon_list, lon_ref))
                collector.add_gps(lat, lon, altitude, "EXIF GPS")
    except Exception:
        pass


def _inspect_jpeg(data: bytes, collector: _Collector) -> None:
    soi = data.find(b"\xff\xd8")
    if soi < 0:
        raise ImageCleanError("Not a valid JPEG file (missing SOI marker).")
    if soi > 0:
        collector.add("jpeg:leading", CAT_OTHER, "Leading data before SOI", f"{soi} bytes")
    segments, trailing = parse_jpeg(data[soi:])
    if trailing:
        collector.add("jpeg:trailing", CAT_OTHER, "Trailing data after image", f"{len(trailing)} bytes")
    components = _jpeg_component_count(segments)
    icc_chunks = 0
    icc_bytes = 0
    for seg in segments:
        marker = seg.marker
        if marker == -1 or seg.entropy:
            continue
        payload = seg.payload or b""
        if marker == 0xE0:
            collector.add("jpeg:jfif", CAT_OTHER, "JFIF header", f"{len(payload)} bytes")
        elif marker == 0xE1:
            if payload.startswith(b"Exif\x00\x00"):
                collector.add("block:jpeg-exif", CAT_OTHER, "EXIF block", f"{len(payload) - 6} bytes")
                _inspect_exif_block(payload[6:], collector)
            elif payload.startswith(b"http://ns.adobe.com/xap/1.0/\x00"):
                prefix_len = len(b"http://ns.adobe.com/xap/1.0/\x00")
                _inspect_xmp(payload[prefix_len:], collector, block_label="XMP block (JPEG APP1)")
            elif payload.startswith(b"http://ns.adobe.com/xmp/extension/\x00"):
                collector.add("block:jpeg-xmp-ext", CAT_XMP, "Extended XMP", f"{len(payload)} bytes")
            else:
                collector.add("block:jpeg-app1", CAT_OTHER, "APP1 metadata", f"{len(payload)} bytes")
        elif marker == 0xE2:
            if payload.startswith(b"ICC_PROFILE\x00"):
                icc_chunks += 1
                icc_bytes += len(payload)
            elif payload.startswith(b"MPF\x00"):
                collector.add("block:jpeg-mpf", CAT_THUMB, "MPF (extra images)", f"{len(payload)} bytes")
            elif payload.startswith(b"FPXR\x00"):
                collector.add("block:jpeg-fpxr", CAT_OTHER, "FlashPix metadata", f"{len(payload)} bytes")
            else:
                collector.add("block:jpeg-app2", CAT_OTHER, "APP2 metadata", f"{len(payload)} bytes")
        elif marker == 0xED:
            if payload.startswith(b"Photoshop 3.0"):
                collector.add("block:jpeg-iptc", CAT_OTHER, "IPTC/Photoshop metadata", f"{len(payload)} bytes")
            else:
                collector.add("block:jpeg-app13", CAT_OTHER, "APP13 metadata", f"{len(payload)} bytes")
        elif marker == 0xEE:
            if not _is_canonical_adobe(seg, components):
                collector.add("block:jpeg-adobe14", CAT_OTHER, "Adobe APP14", f"{len(payload)} bytes")
        elif marker == 0xFE:
            collector.add("jpeg:comment", CAT_TEXT, "Comment", payload.decode("utf-8", "replace"))
        elif marker not in JPEG_STRUCTURAL_MARKERS:
            label = {
                0xE3: "APP3 metadata",
                0xE4: "APP4 metadata",
                0xE5: "APP5 metadata",
                0xE6: "APP6 metadata",
                0xE7: "APP7 metadata",
                0xE8: "APP8 metadata",
                0xE9: "APP9 metadata",
                0xEA: "APP10 metadata",
                0xEB: "APP11 JPEG XT",
                0xEC: "APP12 Ducky",
                0xEF: "APP15 metadata",
            }.get(marker)
            if label is None:
                if 0xE0 <= marker <= 0xEF:
                    label = f"APP{marker - 0xE0} metadata"
                else:
                    label = f"JPEG non-structural marker 0x{marker:02X}"
            collector.add(f"block:jpeg:{label.lower()}", CAT_OTHER, label, f"{len(payload)} bytes")
    if icc_chunks:
        collector.add(
            "block:jpeg-icc",
            CAT_OTHER,
            "ICC color profile",
            f"{icc_bytes} bytes in {icc_chunks} chunk(s)",
        )


def _inspect_png(data: bytes, collector: _Collector, cancel_event: threading.Event | None) -> None:
    chunks, trailing = parse_png(data)
    if trailing:
        collector.add("png:trailing", CAT_OTHER, "Trailing data after image", f"{len(trailing)} bytes")
    text_chunks = 0
    total_text = 0
    for index, chunk in enumerate(chunks):
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Cancelled.")
        ctype = chunk.ctype
        if ctype in PNG_KEEP_CHUNKS:
            continue
        payload = chunk.payload
        if ctype == b"eXIf":
            collector.add("block:png-exif", CAT_OTHER, "EXIF chunk", f"{len(payload)} bytes")
            _inspect_exif_block(payload, collector, label="EXIF chunk")
        elif ctype in (b"tEXt", b"zTXt", b"iTXt"):
            keyword = _png_text_keyword(chunk)
            text_chunks += 1
            if text_chunks > _MAX_TEXT_CHUNKS:
                collector.add("png:text-limit", CAT_TEXT, "PNG text chunks", "chunk limit reached; remaining text chunks not inspected")
                continue
            remaining = _MAX_TEXT_TOTAL_DECOMPRESSED - total_text
            if remaining <= 0:
                collector.add("png:text-limit", CAT_TEXT, "PNG text chunks", "decompressed text limit reached")
                continue
            parsed = _png_text_payload(chunk, max_decompressed=min(_MAX_TEXT_DECOMPRESSED, remaining))
            if parsed is None:
                collector.add(
                    f"png:text-undecoded:{index}",
                    CAT_TEXT,
                    f"PNG text metadata ({keyword or ctype.decode('latin-1', 'replace')})",
                    "present but could not decode (malformed or size limit)",
                )
                continue
            parsed_key, text = parsed
            total_text += len(text)
            if parsed_key.lower() == "xml:com.adobe.xmp" or keyword.lower() == "xml:com.adobe.xmp":
                _inspect_xmp(text, collector, block_label="XMP block (PNG text)")
            else:
                collector.add(
                    f"png:text:{parsed_key.lower()}",
                    CAT_TEXT,
                    f"PNG text: {parsed_key or '(unnamed)'}",
                    text,
                )
        elif ctype == b"iCCP":
            collector.add("block:png-iccp", CAT_OTHER, "ICC color profile", f"{len(payload)} bytes")
        elif ctype == b"tIME":
            if len(payload) == 7:
                year, month, day, hour, minute, second = struct.unpack(">HBBBBB", payload)
                collector.add(
                    "png:tIME",
                    CAT_TIME,
                    "PNG modification time",
                    f"{year:04d}-{month:02d}-{day:02d} {hour:02d}:{minute:02d}:{second:02d} UTC",
                )
            else:
                collector.add("block:png-time", CAT_TIME, "Timestamp", "present")
        else:
            label = {
                b"pHYs": "Pixel density",
                b"gAMA": "Gamma metadata",
                b"cHRM": "Chromaticity metadata",
                b"sRGB": "sRGB rendering metadata",
                b"sBIT": "Significant bits metadata",
                b"bKGD": "Background metadata",
                b"hIST": "Histogram metadata",
                b"sPLT": "Suggested palette metadata",
                b"cICP": "Color primaries metadata",
                b"mDCV": "Mastering display metadata",
                b"cLLI": "Content light metadata",
            }.get(ctype, f"PNG {ctype.decode('latin-1', 'replace')} chunk")
            collector.add(f"block:png:{label.lower()}", CAT_OTHER, label, f"{len(payload)} bytes")


def _inspect_webp(data: bytes, collector: _Collector) -> None:
    chunks, trailing = parse_webp(data)
    if trailing:
        collector.add("webp:trailing", CAT_OTHER, "Trailing data after image", f"{len(trailing)} bytes")
    for chunk in chunks:
        fourcc = chunk.fourcc
        payload = chunk.payload
        if fourcc == b"VP8X" and payload:
            flags = payload[0]
            for flag, label in ((0x20, "ICC color profile"), (0x08, "EXIF"), (0x04, "XMP")):
                if flags & flag:
                    collector.add(f"webp:vp8x:{label}", CAT_OTHER, f"VP8X flag: {label}", "advertised")
            continue
        if fourcc in WEBP_KEEP_CHUNKS:
            continue
        if fourcc == b"EXIF":
            collector.add("block:webp-exif", CAT_OTHER, "EXIF chunk", f"{len(payload)} bytes")
            _inspect_exif_block(payload, collector, label="EXIF chunk")
        elif fourcc == b"XMP ":
            _inspect_xmp(payload, collector, block_label="XMP block (WebP)")
        elif fourcc == b"ICCP":
            collector.add("block:webp-iccp", CAT_OTHER, "ICC color profile", f"{len(payload)} bytes")
        else:
            name = fourcc.decode("latin-1", "replace")
            collector.add(f"block:webp:{name}", CAT_OTHER, f"WebP {name} chunk", f"{len(payload)} bytes")


def _add_named_blocks(names: list[str], collector: _Collector) -> None:
    for name in names:
        if name == INSPECT_FAILED_LABEL:
            collector.inspection_failed = True
            collector.add("block:inspect-failed", CAT_OTHER, "Metadata inspection", "inspection failed")
            continue
        if name == "Pixel density":
            # BMP/TIFF always carry a default display-density header; it is not
            # identifying metadata and the cleaner intentionally leaves it alone.
            continue
        lower = name.lower()
        if "xmp" in lower:
            category = CAT_XMP
        elif "thumbnail" in lower or "preview" in lower:
            category = CAT_THUMB
        else:
            category = CAT_OTHER
        collector.add(f"block:{lower}", category, name, "present")


def _safe_tiff_value(value: object) -> str:
    if isinstance(value, (bytes, bytearray)):
        if len(value) <= 128:
            try:
                decoded = bytes(value).decode("utf-8")
                if all(ch.isprintable() or ch in "\t\r\n" for ch in decoded):
                    return decoded
            except UnicodeDecodeError:
                pass
        return f"({len(value)} bytes)"
    if isinstance(value, (tuple, list)):
        if len(value) > 16:
            return ", ".join(_safe_number(v) for v in value[:16]) + f", … ({len(value)} values)"
        return ", ".join(_safe_number(v) for v in value)
    if isinstance(value, dict):
        return f"({len(value)} entries)"
    return _safe_text_value(value)


def _safe_text_value(value: object) -> str:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).decode("utf-8", "replace")
    return str(value)


_TIFF_FIELD_MAP: dict[str, tuple[str, str, str]] = {
    "Make": ("tiff:Make", CAT_CAMERA, "Camera make"),
    "Model": ("tiff:Model", CAT_CAMERA, "Camera model"),
    "Software": ("tiff:Software", CAT_SOFTWARE, "Software"),
    "DateTime": ("tiff:DateTime", CAT_TIME, "File change date/time"),
    "Artist": ("tiff:Artist", CAT_OWNER, "Artist / author"),
    "Copyright": ("tiff:Copyright", CAT_OWNER, "Copyright"),
    "HostComputer": ("tiff:HostComputer", CAT_SOFTWARE, "Host computer"),
    "ImageDescription": ("tiff:ImageDescription", CAT_TEXT, "Image description"),
    "CameraOwnerName": ("tiff:CameraOwnerName", CAT_OWNER, "Camera owner"),
    "CameraSerialNumber": ("tiff:CameraSerialNumber", CAT_CAMERA, "Camera serial"),
    "BodySerialNumber": ("tiff:BodySerialNumber", CAT_CAMERA, "Camera body serial"),
    "LensMake": ("tiff:LensMake", CAT_CAMERA, "Lens make"),
    "LensModel": ("tiff:LensModel", CAT_CAMERA, "Lens model"),
    "LensSerialNumber": ("tiff:LensSerialNumber", CAT_CAMERA, "Lens serial"),
    "DateTimeOriginal": ("tiff:DateTimeOriginal", CAT_TIME, "Date/time original"),
    "DateTimeDigitized": ("tiff:DateTimeDigitized", CAT_TIME, "Date/time digitized"),
    "OriginalRawFileName": ("tiff:OriginalRawFileName", CAT_RAW, "Original raw file name"),
    "PreviewApplicationName": ("tiff:PreviewApplicationName", CAT_RAW, "Preview application name"),
    "PreviewApplicationVersion": ("tiff:PreviewApplicationVersion", CAT_RAW, "Preview application version"),
    "PreviewApplicationDate": ("tiff:PreviewApplicationDate", CAT_RAW, "Preview application date"),
    "PreviewDateTime": ("tiff:PreviewDateTime", CAT_RAW, "Preview date/time"),
    "AsShotProfileName": ("tiff:AsShotProfileName", CAT_RAW, "Camera profile name"),
    "ProfileName": ("tiff:ProfileName", CAT_RAW, "Profile name"),
    "RawImageDigest": ("tiff:RawImageDigest", CAT_RAW, "Raw image digest"),
    "NewRawImageDigest": ("tiff:NewRawImageDigest", CAT_RAW, "New raw image digest"),
    "OriginalRawFileDigest": ("tiff:OriginalRawFileDigest", CAT_RAW, "Original raw file digest"),
    "UniqueCameraModel": ("tiff:UniqueCameraModel", CAT_CAMERA, "Unique camera model"),
    "DNGPrivateData": ("tiff:DNGPrivateData", CAT_RAW, "DNG private data"),
}

_TIFF_INTERESTING = set(_TIFF_FIELD_MAP) | {
    "MakerNote", "MakerNotes", "XMP", "IPTC", "Photoshop",
    "PreviewImage", "ThumbnailImage", "JpgFromRaw", "OtherImage",
    "NewSubfileType", "SubfileType", "OpcodeList", "OpcodeList1", "OpcodeList2", "OpcodeList3",
    "GPSInfo", "InterColorProfile",
}


def _inspect_tiff_or_raw(path: Path, data: bytes, ext: str, collector: _Collector) -> None:
    is_raw = ext in RAW_EXTENSIONS
    if is_raw:
        _add_named_blocks(_raw_metadata_names(path, data=data), collector)
    try:
        with Image.open(io.BytesIO(data)) as im:
            explicit_exif = im.info.get("exif")
            if isinstance(explicit_exif, (bytes, bytearray)) and explicit_exif:
                _inspect_exif_block(bytes(explicit_exif), collector, label="EXIF")
            xmp = im.info.get("xmp") or im.info.get("XML:com.adobe.xmp")
            if isinstance(xmp, (bytes, bytearray, str)) and xmp:
                _inspect_xmp(xmp, collector)
            icc = im.info.get("icc_profile")
            if isinstance(icc, (bytes, bytearray)) and icc:
                collector.add("block:icc", CAT_OTHER, "ICC color profile", f"{len(icc)} bytes")
            comment = im.info.get("comment")
            if comment:
                collector.add("image:comment", CAT_TEXT, "Comment", _safe_text_value(comment))
            try:
                gps = im.getexif().get_ifd(0x8825)
                if gps and not any(point.source == "EXIF GPS" for point in collector.gps):
                    _inspect_pillow_gps_dict(dict(gps), collector)
            except Exception:
                pass
    except Exception:
        pass

    try:
        import tifffile
    except Exception:
        return
    try:
        with tifffile.TiffFile(io.BytesIO(data)) as tif:
            for page_index, page in enumerate(_iter_tiff_pages(tif.pages)):
                if is_raw and page_index > 64:
                    break
                tags = getattr(page, "tags", None)
                if tags is None:
                    continue
                for tag_obj in tags.values():
                    name = getattr(tag_obj, "name", "")
                    code = getattr(tag_obj, "code", None)
                    interesting = (
                        name in _TIFF_INTERESTING
                        or name == "InterColorProfile"
                        or (code is not None and code in TIFF_FORBIDDEN_TAGS)
                    )
                    if not interesting:
                        continue
                    try:
                        value = tag_obj.value
                    except Exception:
                        continue
                    if name in ("MakerNote", "MakerNotes"):
                        length = len(value) if hasattr(value, "__len__") else 0
                        collector.add("tiff:MakerNote", CAT_CAMERA, "MakerNote (vendor metadata)", f"{length} bytes" if length else "present")
                    elif name == "XMP":
                        if value:
                            _inspect_xmp(value, collector)
                    elif name == "InterColorProfile":
                        length = len(value) if hasattr(value, "__len__") else 0
                        collector.add("block:icc", CAT_OTHER, "ICC color profile", f"{length} bytes" if length else "present")
                    elif name == "GPSInfo":
                        if isinstance(value, dict):
                            _inspect_pillow_gps_dict(value, collector)
                        else:
                            collector.add("tiff:GPSInfo", CAT_GPS, "GPS information", _safe_tiff_value(value))
                    elif name in _TIFF_FIELD_MAP:
                        key, category, label = _TIFF_FIELD_MAP[name]
                        collector.add(key, category, label, _safe_tiff_value(value))
                    elif name in ("PreviewImage", "ThumbnailImage", "JpgFromRaw", "OtherImage"):
                        length = len(value) if hasattr(value, "__len__") else 0
                        collector.add(f"tiff:{name}", CAT_THUMB, "Embedded preview image", f"{length} bytes" if length else "present")
                    elif name in ("NewSubfileType", "SubfileType"):
                        if value not in (0, None) and page_index > 0:
                            collector.add("tiff:preview-page", CAT_THUMB, "Embedded preview image", f"page {page_index + 1}")
                    elif name in ("OpcodeList", "OpcodeList1", "OpcodeList2", "OpcodeList3", "DNGPrivateData"):
                        length = len(value) if hasattr(value, "__len__") else 0
                        collector.add(f"tiff:{name}", CAT_RAW, "DNG opcode/edit data", f"{length} bytes" if length else "present")
                    elif name in ("IPTC", "Photoshop"):
                        length = len(value) if hasattr(value, "__len__") else 0
                        collector.add(f"tiff:{name}", CAT_OTHER, f"TIFF {name} metadata", f"{length} bytes" if length else "present")
                    elif code is not None and code in TIFF_FORBIDDEN_TAGS:
                        label = TIFF_FORBIDDEN_TAGS[code]
                        if code in (34665, 34853, 40965, 34377, 33723):
                            length = len(value) if hasattr(value, "__len__") else 0
                            collector.add(f"tiff:tag:{code}", CAT_OTHER, label, f"{length} bytes" if length else "present")
                        else:
                            collector.add(f"tiff:tag:{code}", CAT_OTHER, label, _safe_tiff_value(value))
    except Exception:
        collector.add("tiff:parse-error", CAT_OTHER, "TIFF/RAW metadata parser", "could not parse full tag table")


def _inspect_heif_boxes(data: bytes, collector: _Collector) -> None:
    """List HEIF/AVIF metadata items and boxes (bounded, best effort)."""
    top: list[tuple[bytes, int, int]] = []
    try:
        for box in _iter_iso_boxes(data, 0, len(data)):
            top.append(box)
            if len(top) > 4096:
                return
    except Exception:
        return

    def walk_meta(start: int, end: int, depth: int) -> None:
        if depth > 8 or end - start < 4:
            return
        count = 0
        try:
            for typ, pstart, pend in _iter_iso_boxes(data, start + 4, end):
                count += 1
                if count > 4096:
                    return
                if typ == b"uuid":
                    collector.add("heif:uuid", CAT_OTHER, "HEIF uuid metadata box", f"{pend - pstart} bytes")
                elif typ in (b"XMP_", b"XMP "):
                    _inspect_xmp(data[pstart : min(pend, pstart + MAX_XMP_BYTES)], collector, block_label="XMP block (HEIF box)")
                elif typ == b"iinf":
                    _inspect_heif_iinf(data, pstart, pend, collector)
                elif typ == b"iprp":
                    try:
                        child_count = 0
                        for child, cstart, cend in _iter_iso_boxes(data, pstart, pend):
                            child_count += 1
                            if child_count > 4096:
                                break
                            if child == b"ipco":
                                prop_count = 0
                                for prop, _ps, _pe in _iter_iso_boxes(data, cstart, cend):
                                    prop_count += 1
                                    if prop_count > 4096:
                                        break
                                    if prop in (b"irot", b"imir", b"auxC"):
                                        collector.add(
                                            f"heif:prop:{prop.decode('latin-1', 'replace')}",
                                            CAT_OTHER,
                                            f"HEIF property: {prop.decode('latin-1', 'replace')}",
                                            "present",
                                        )
                    except Exception:
                        pass
                elif typ == b"meta":
                    walk_meta(pstart, pend, depth + 1)
        except Exception:
            return

    for typ, pstart, pend in top:
        if typ == b"uuid":
            collector.add("heif:uuid", CAT_OTHER, "HEIF uuid metadata box", f"{pend - pstart} bytes")
        elif typ in (b"XMP_", b"XMP "):
            _inspect_xmp(data[pstart : min(pend, pstart + MAX_XMP_BYTES)], collector, block_label="XMP block (HEIF box)")
        elif typ == b"meta":
            walk_meta(pstart, pend, 0)
        elif typ == b"mdat":
            continue


def _inspect_heif_iinf(data: bytes, start: int, end: int, collector: _Collector) -> None:
    try:
        if end - start < 6:
            return
        version = data[start]
        count_size = 2 if version == 0 else 4
        if end - start < 4 + count_size:
            return
        count = 0
        for typ, pstart, pend in _iter_iso_boxes(data, start + 4 + count_size, end):
            count += 1
            if count > 4096:
                break
            if typ != b"infe" or pend - pstart < 12:
                continue
            infe_version = data[pstart]
            type_offset = 8 if infe_version == 2 else 10 if infe_version == 3 else -1
            if type_offset < 0 or pend - pstart < type_offset + 4:
                continue
            item_type = data[pstart + type_offset : pstart + type_offset + 4]
            if item_type in (b"Exif", b"mime", b"uri ", b"uuid"):
                label = item_type.decode("latin-1", "replace").strip()
                collector.add(
                    f"heif:item:{label.lower()}",
                    CAT_XMP if label == "mime" else CAT_OTHER,
                    f"HEIF metadata item: {label}",
                    f"{pend - pstart} bytes",
                )
    except Exception:
        return


def _inspect_pillow_generic(path: Path, data: bytes, ext: str, collector: _Collector) -> None:
    names = _pillow_metadata_names(path, data=data, ext=ext)
    _add_named_blocks(names, collector)
    try:
        with Image.open(io.BytesIO(data)) as im:
            exif_blob = _pillow_exif_bytes(im)
            if exif_blob:
                _inspect_exif_block(exif_blob, collector, label="EXIF")
            xmp = im.info.get("xmp") or im.info.get("XML:com.adobe.xmp")
            if isinstance(xmp, (bytes, bytearray, str)) and xmp:
                _inspect_xmp(xmp, collector)
            comment = im.info.get("comment")
            if comment:
                collector.add("image:comment", CAT_TEXT, "Comment", _safe_text_value(comment))
            try:
                gps = im.getexif().get_ifd(0x8825)
                if gps and not any(point.source == "EXIF GPS" for point in collector.gps):
                    _inspect_pillow_gps_dict(dict(gps), collector)
            except Exception:
                pass
    except Exception:
        pass
    if ext in (".avif", ".heic", ".heif"):
        _inspect_heif_boxes(data, collector)


def _inspect_image(path: Path, ext: str, data: bytes, collector: _Collector, cancel_event: threading.Event | None) -> None:
    if ext in RAW_EXTENSIONS:
        _inspect_tiff_or_raw(path, data, ext, collector)
    elif ext in JPEG_EXTENSIONS:
        _inspect_jpeg(data, collector)
    elif ext == ".png":
        _inspect_png(data, collector, cancel_event)
    elif ext == ".webp":
        _inspect_webp(data, collector)
    elif ext in (".tif", ".tiff"):
        _inspect_tiff_or_raw(path, data, ext, collector)
    else:
        _inspect_pillow_generic(path, data, ext, collector)


# ---------------------------------------------------------------------------
# Video inspector
# ---------------------------------------------------------------------------


_VIDEO_TAG_LABELS = {
    "location": "Location",
    "location-eng": "Location",
    "creation_time": "Creation time",
    "title": "Title",
    "artist": "Artist",
    "author": "Author",
    "comment": "Comment",
    "description": "Description",
    "copyright": "Copyright",
    "album": "Album",
    "album_artist": "Album artist",
    "genre": "Genre",
    "composer": "Composer",
    "encoder": "Encoder",
    "make": "Camera make",
    "model": "Camera model",
    "software": "Software",
    "handler_name": "Handler name",
    "vendor_id": "Vendor ID",
    "language": "Language",
    "com.apple.quicktime.location.ISO6709": "GPS location (QuickTime)",
    "com.apple.quicktime.make": "Camera make (QuickTime)",
    "com.apple.quicktime.model": "Camera model (QuickTime)",
    "com.apple.quicktime.software": "Software (QuickTime)",
    "com.apple.quicktime.creationdate": "Creation date (QuickTime)",
    "com.apple.quicktime.description": "Description (QuickTime)",
    "com.apple.quicktime.artist": "Artist (QuickTime)",
    "com.apple.quicktime.author": "Author (QuickTime)",
    "com.apple.quicktime.copyright": "Copyright (QuickTime)",
    "com.apple.quicktime.comment": "Comment (QuickTime)",
    "com.apple.quicktime.keywords": "Keywords (QuickTime)",
    "com.apple.quicktime.title": "Title (QuickTime)",
    "com.apple.quicktime.displayname": "Display name (QuickTime)",
    "com.android.manufacturer": "Android manufacturer",
    "com.android.model": "Android model",
    "com.android.version": "Android version",
    "com.android.capture.fps": "Android capture fps",
    "sensor": "Sensor",
    "xyz": "Location",
}


def _video_tag_category(key: str) -> str:
    k = key.lower()
    if "location" in k or "gps" in k:
        return CAT_GPS
    if "creation" in k or "date" in k or "timecode" in k:
        return CAT_TIME
    if any(token in k for token in ("make", "model", "camera", "lens")):
        return CAT_CAMERA
    if any(token in k for token in ("serial", "owner", "device", "hardware", "uuid", "identifier")):
        return CAT_CAMERA
    if any(token in k for token in ("software", "firmware", "host", "computer")) or k.startswith("com.android"):
        return CAT_SOFTWARE
    if "encoder" in k or "writing" in k or "handler" in k or "vendor" in k:
        return CAT_SOFTWARE
    if "xmp" in k:
        return CAT_XMP
    if k in {
        "title", "artist", "author", "comment", "description", "copyright",
        "album", "album_artist", "genre", "composer", "lyrics", "synopsis",
        "displayname", "keywords", "subject", "publisher",
    }:
        return CAT_TEXT
    if k.startswith("com.apple.quicktime"):
        return CAT_OTHER
    return CAT_OTHER


def _video_tag_label(key: str) -> str:
    k = key.lower()
    if k.startswith("com.apple.quicktime.location"):
        return "GPS location (QuickTime)"
    if k.startswith("com.apple.quicktime.make"):
        return "Camera make (QuickTime)"
    if k.startswith("com.apple.quicktime.model"):
        return "Camera model (QuickTime)"
    if k in _VIDEO_TAG_LABELS:
        return _VIDEO_TAG_LABELS[k]
    return key


def _scan_mp4_metadata_boxes(
    path: Path,
    *,
    cancel_event: threading.Event | None = None,
) -> list[tuple[str, str]]:
    """Return (label, value) metadata box findings for MP4-family files."""
    findings: list[tuple[str, str]] = []
    seen: set[str] = set()
    state = {"boxes": 0, "deadline": time.monotonic() + MAX_MP4_SCAN_SECONDS}

    def add(path_label: str, size: int) -> None:
        if path_label in seen or len(findings) >= 80:
            return
        seen.add(path_label)
        findings.append((f"MP4 metadata box: {path_label}", f"{size} bytes"))

    fd: int | None = None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return findings
        file_size = st.st_size
        if file_size < 8:
            return findings
        with os.fdopen(fd, "rb") as handle:
            fd = None

            def scan(start: int, end: int, prefix: str, depth: int) -> None:
                if depth > 32:
                    return
                pos = start
                while pos < end:
                    if cancel_event is not None and cancel_event.is_set():
                        return
                    state["boxes"] += 1
                    if state["boxes"] > MAX_MP4_SCAN_BOXES or time.monotonic() > state["deadline"]:
                        return
                    if end - pos < 8:
                        return
                    handle.seek(pos)
                    header = handle.read(16)
                    parsed = _box_size_type(header)
                    if parsed is None:
                        return
                    size, typ, header_len = parsed
                    if size == -1:
                        size = end - pos
                    if size < header_len or pos + size > end:
                        return
                    payload_start = pos + header_len
                    payload_len = size - header_len
                    label = typ.decode("latin-1", "replace")
                    here = f"{prefix}/{label}" if prefix else label
                    if typ in (b"mdat", b"ftyp", b"styp", b"sidx", b"free", b"skip", b"wide"):
                        pos += size
                        continue
                    if typ in (b"uuid", b"XMP_", b"XMP "):
                        if payload_len > 0:
                            add(here, payload_len)
                        pos += size
                        continue
                    if typ[:1] == b"\xa9":
                        if payload_len > 0:
                            add(here, payload_len)
                        pos += size
                        continue
                    if typ == b"keys":
                        if payload_len > 0:
                            add(here, payload_len)
                        pos += size
                        continue
                    if typ == b"ilst":
                        if payload_len > 0:
                            add(here, payload_len)
                        pos += size
                        continue
                    if typ == b"meta":
                        child_start = payload_start
                        if payload_len >= 8:
                            handle.seek(payload_start)
                            first = handle.read(16)
                            parsed_first = _box_size_type(first)
                            if parsed_first is not None and parsed_first[1] in (
                                b"hdlr", b"ilst", b"keys", b"free", b"skip",
                            ):
                                child_start = payload_start
                            else:
                                child_start = payload_start + 4
                        elif payload_len > 4:
                            child_start = payload_start + 4
                        else:
                            pos += size
                            continue
                        scan(child_start, pos + size, here, depth + 1)
                        pos += size
                        continue
                    if typ == b"udta" or typ in _MP4_CONTAINERS:
                        scan(payload_start, pos + size, here, depth + 1)
                        pos += size
                        continue
                    if typ in _MP4_STRUCTURAL_CHILDREN or typ in _MP4_TOP_LEVEL_STRUCTURAL or typ in _MP4_SAMPLE_CHILDREN:
                        pos += size
                        continue
                    pos += size
            scan(0, file_size, "", 0)
    except OSError:
        return findings
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
    return findings


def _inspect_video(path: Path, st: os.stat_result, collector: _Collector, cancel_event: threading.Event | None) -> None:
    if st.st_size > MAX_VIDEO_INPUT_BYTES:
        raise InspectionError(
            f"Video is too large to inspect (limit: {MAX_VIDEO_INPUT_BYTES // (1024 * 1024)} MB input)."
        )
    try:
        probe = run_ffprobe_json(path, cancel_event=cancel_event)
    except ToolError as exc:
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Cancelled.") from exc
        raise
    _validate_probe(probe)

    fmt = probe.get("format", {})
    format_tags = fmt.get("tags") or {}
    format_keys_lower = {str(k).lower() for k in format_tags}
    for key, value in format_tags.items():
        k_lower = str(key).lower()
        if k_lower in ALLOWED_FORMAT_TAGS:
            continue
        if k_lower.endswith("-eng") and k_lower[:-4] in format_keys_lower:
            continue
        category = _video_tag_category(str(key))
        label = _video_tag_label(str(key))
        text = _safe_text_value(value)
        collector.add(f"video:format:{k_lower}", category, label, text)
        if category == CAT_GPS:
            parsed = _parse_iso6709(text)
            if parsed is not None:
                collector.add_gps(parsed[0], parsed[1], parsed[2], f"Video tag {key}")

    for index, stream in enumerate(probe.get("streams", [])):
        stream_type = str(stream.get("codec_type", "stream"))
        tags = stream.get("tags") or {}
        for key, value in tags.items():
            k_lower = str(key).lower()
            text = _safe_text_value(value)
            if k_lower == "language":
                if text.strip().lower() == "und":
                    continue
            elif k_lower == "vendor_id" and text.strip() in {"[0][0][0][0]", "FFMP"}:
                continue
            elif k_lower == "handler_name" and text.strip().lower() in GENERIC_HANDLER_NAMES:
                continue
            category = _video_tag_category(str(key))
            label = f"Stream {index + 1} ({stream_type}): {_video_tag_label(str(key))}"
            collector.add(f"video:stream:{index}:{k_lower}", category, label, text)
            if category == CAT_GPS:
                parsed = _parse_iso6709(text)
                if parsed is not None:
                    collector.add_gps(parsed[0], parsed[1], parsed[2], f"Stream {index + 1} tag {key}")

    chapters = probe.get("chapters") or []
    if chapters:
        collector.add("video:chapters", CAT_OTHER, "Chapters", f"{len(chapters)} chapter(s)")
        for index, chapter in enumerate(chapters):
            tags = chapter.get("tags") or {}
            if not tags:
                collector.add(f"video:chapter:{index}:untitled", CAT_OTHER, f"Chapter {index + 1}", "untitled")
            for key, value in tags.items():
                collector.add(
                    f"video:chapter:{index}:{str(key).lower()}",
                    CAT_OTHER,
                    f"Chapter {index + 1}: {_video_tag_label(str(key))}",
                    _safe_text_value(value),
                )

    attached = _attached_pics(probe)
    if attached:
        details = []
        for stream in attached[:8]:
            codec = str(stream.get("codec_name", "image"))
            width = stream.get("width")
            height = stream.get("height")
            if isinstance(width, int) and isinstance(height, int):
                details.append(f"{codec} {width}×{height}")
            else:
                details.append(codec)
        collector.add(
            "video:cover-art",
            CAT_THUMB,
            "Embedded cover art",
            f"{len(attached)} image(s): " + ", ".join(details),
        )

    extras = _other_streams(probe)
    if extras:
        groups: dict[str, list[str]] = {}
        for stream in extras:
            ctype = str(stream.get("codec_type", "unknown"))
            codec = str(stream.get("codec_name", ""))
            groups.setdefault(ctype, []).append(codec)
        labels = {
            "data": "Data/timecode tracks",
            "subtitle": "Subtitle tracks",
            "attachment": "Attachments",
        }
        summary = ", ".join(
            f"{labels.get(ctype, ctype)} ({len(codecs)}"
            + (": " + "/".join(dict.fromkeys(codecs)) if any(codecs) else "")
            + ")"
            for ctype, codecs in groups.items()
        )
        collector.add("video:extra-streams", CAT_OTHER, "Extra tracks", summary)

    format_name = str(fmt.get("format_name", ""))
    if any(token in format_name for token in ("mp4", "mov", "m4a", "3gp", "3g2", "mj2")):
        for label, value in _scan_mp4_metadata_boxes(path, cancel_event=cancel_event):
            collector.add(
                f"mp4box:{label}",
                CAT_OTHER,
                label,
                value,
            )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def inspect_metadata(path: str | Path, *, cancel_event: threading.Event | None = None) -> MetadataReport:
    """Inspect a media file read-only and return structured metadata fields."""
    path = Path(path)
    try:
        st = path.lstat()
    except OSError as exc:
        return MetadataReport(path=path, kind=detect_kind(path), error=f"Could not inspect file: {exc}")
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return MetadataReport(path=path, kind=detect_kind(path), error="Not a regular file (symlinks are not followed).")
    kind = detect_kind(path)
    if kind is None:
        return MetadataReport(path=path, kind=None, size=st.st_size, error="Unsupported file type.")
    collector = _Collector()
    try:
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Cancelled.")
        if kind is MediaKind.IMAGE:
            if st.st_size > MAX_IMAGE_INPUT_BYTES:
                raise InspectionError(
                    f"Image is too large to inspect (limit: {MAX_IMAGE_INPUT_BYTES // (1024 * 1024)} MB compressed input)."
                )
            data, _st = _read_file_nofollow(path, MAX_IMAGE_INPUT_BYTES, cancel_event=cancel_event)
            _inspect_image(path, path.suffix.lower(), data, collector, cancel_event)
        else:
            _inspect_video(path, st, collector, cancel_event)
        if collector.inspection_failed:
            return MetadataReport(
                path=path,
                kind=kind,
                size=st.st_size,
                fields=sorted(collector.fields, key=lambda f: (_category_rank(f.category), f.label.lower(), f.key)),
                gps=collector.gps,
                error="Could not inspect image metadata.",
                truncated=collector.truncated,
            )
    except InterruptedError:
        return MetadataReport(path=path, kind=kind, size=st.st_size, error="Cancelled.")
    except (InspectionError, ImageCleanError, VideoCleanError, ToolError, OSError) as exc:
        return MetadataReport(path=path, kind=kind, size=st.st_size, error=str(exc) or exc.__class__.__name__)
    except Exception as exc:
        return MetadataReport(path=path, kind=kind, size=st.st_size, error=f"Could not inspect metadata: {exc}")
    fields = sorted(collector.fields, key=lambda f: (_category_rank(f.category), f.label.lower(), f.key))
    return MetadataReport(
        path=path,
        kind=kind,
        size=st.st_size,
        fields=fields,
        gps=collector.gps,
        truncated=collector.truncated,
    )


def _build_diff(
    before: MetadataReport,
    after: MetadataReport | None,
    *,
    output_requested: bool,
    after_error: str | None,
) -> list[DiffRow]:
    if before.error:
        return []
    after_ok = output_requested and after is not None and not after.error and after_error is None
    after_map = {item.key: item for item in (after.fields if after is not None and not after.error else [])}
    before_map = {item.key: item for item in before.fields}
    rows: list[DiffRow] = []
    for item in before.fields:
        other = after_map.get(item.key)
        if other is not None:
            if after_ok:
                status = "Unchanged" if other.value == item.value else "Changed"
            else:
                status = "Not verified"
            rows.append(
                DiffRow(
                    key=item.key,
                    category=item.category,
                    label=item.label,
                    before=item.value,
                    after=other.value if after_ok else None,
                    status=status,
                )
            )
        else:
            if not output_requested:
                status = "Present"
            elif after_ok:
                status = "Removed"
            else:
                status = "Not verified"
            rows.append(
                DiffRow(
                    key=item.key,
                    category=item.category,
                    label=item.label,
                    before=item.value,
                    after=None,
                    status=status,
                )
            )
    for item in after.fields if after is not None and not after.error else []:
        if item.key not in before_map:
            rows.append(
                DiffRow(
                    key=item.key,
                    category=item.category,
                    label=item.label,
                    before=None,
                    after=item.value,
                    status="Added" if after_ok else "Not verified",
                )
            )
    rows.sort(key=lambda row: (_category_rank(row.category), row.label.lower(), row.key))
    return rows


def compare_metadata(
    source: str | Path,
    output: str | Path | None = None,
    *,
    cancel_event: threading.Event | None = None,
) -> MetadataComparison:
    """Inspect source and optional cleaned output, returning a field diff."""
    source_path = Path(source)
    output_path = Path(output) if output is not None else None
    before = inspect_metadata(source_path, cancel_event=cancel_event)
    after: MetadataReport | None = None
    after_error: str | None = None
    if output_path is not None:
        if cancel_event is not None and cancel_event.is_set():
            after_error = "Cancelled."
        else:
            try:
                exists = output_path.exists()
            except OSError:
                exists = False
            if not exists:
                after_error = "Cleaned output file was not found."
            else:
                after = inspect_metadata(output_path, cancel_event=cancel_event)
                if after.error:
                    after_error = after.error
    rows = _build_diff(before, after, output_requested=output_path is not None, after_error=after_error)
    error: str | None = None
    if before.error:
        error = f"Could not inspect source: {before.error}"
    elif after_error and after_error != "Cancelled.":
        error = f"Could not inspect cleaned output: {after_error}"
    return MetadataComparison(
        source=source_path,
        output=output_path,
        before=before,
        after=after,
        rows=rows,
        error=error,
        output_requested=output_path is not None,
        after_error=after_error,
    )


__all__ = [
    "CATEGORY_ORDER",
    "DiffRow",
    "GeoPoint",
    "InspectionError",
    "MetadataComparison",
    "MetadataField",
    "MetadataReport",
    "compare_metadata",
    "inspect_metadata",
]
