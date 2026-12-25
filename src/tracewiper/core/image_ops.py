"""Image metadata inspection, lossless/re-encode cleaning, and verification.

Supported formats: JPEG, PNG/APNG, WebP (including animation), TIFF, BMP, GIF,
AVIF, and HEIC/HEIF (when pillow-heif is available).
"""

from __future__ import annotations

import io
import os
import re
import shutil
import struct
import subprocess
import threading
import zlib
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

from .constants import JPEG_EXTENSIONS, RAW_EXTENSIONS, create_private_workdir, publish_output
from .models import Action, MediaKind, ProcessResult, VerificationReport
from .tools import filesystem_metadata_audit, jpegtran_path

try:  # Optional HEIC/HEIF support
    from pillow_heif import register_heif_opener

    register_heif_opener()
    HEIF_AVAILABLE = True
except Exception:  # pragma: no cover - depends on optional package
    HEIF_AVAILABLE = False

# Allow large camera panoramas while still bounding hostile inputs.
Image.MAX_IMAGE_PIXELS = 150_000_000
# Whole-file byte budgets prevent compressed/sparse files from exhausting RAM.
MAX_IMAGE_INPUT_BYTES = int(os.environ.get("TRACEWIPER_MAX_IMAGE_INPUT_MB", "512")) * 1024 * 1024
MAX_IMAGE_OUTPUT_BYTES = int(os.environ.get("TRACEWIPER_MAX_IMAGE_OUTPUT_MB", "1024")) * 1024 * 1024
# Decoded pixel/memory budgets account for frame copies and RGBA conversion.
MAX_MULTIFRAME_PIXELS = 100_000_000
MAX_IMAGE_MEMORY_BYTES = 1536 * 1024 * 1024


def _read_limited(path: Path, limit: int | None = None) -> bytes:
    """Read a file while enforcing a hard byte budget."""
    limit = MAX_IMAGE_INPUT_BYTES if limit is None else limit
    with open(path, "rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ImageCleanError(
            f"Image is too large (limit: {limit // (1024 * 1024)} MB compressed input)."
        )
    return data


def _check_input_size(path: Path, limit: int | None = None) -> None:
    limit = MAX_IMAGE_INPUT_BYTES if limit is None else limit
    try:
        size = path.stat().st_size
    except OSError:
        return
    if size > limit:
        raise ImageCleanError(
            f"Image is too large (limit: {limit // (1024 * 1024)} MB compressed input)."
        )

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PNG_KEEP_CHUNKS = {b"IHDR", b"PLTE", b"IDAT", b"IEND", b"tRNS", b"acTL", b"fcTL", b"fdAT"}
WEBP_KEEP_CHUNKS = {b"VP8X", b"VP8 ", b"VP8L", b"ALPH", b"ANIM", b"ANMF"}
WEBP_METADATA_FLAGS = 0x20 | 0x08 | 0x04  # ICC | EXIF | XMP
WEBP_FEATURE_FLAGS = 0x10 | 0x02  # Alpha | Animation

JPEG_REMOVABLE_MARKERS = set(range(0xE0, 0xF0)) | {0xFE}
JPEG_STANDALONE_MARKERS = {0x01, 0xD8, 0xD9, *range(0xD0, 0xD8)}
JPEG_SOF_MARKERS = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}

TIFF_FORBIDDEN_TAGS: dict[int, str] = {
    270: "Image description",
    271: "Camera make",
    272: "Camera model",
    305: "Software",
    306: "Date/time",
    315: "Artist",
    316: "Host computer",
    33432: "Copyright",
    33723: "IPTC",
    34377: "Photoshop metadata",
    34665: "EXIF",
    34853: "GPS",
    36867: "Date/time original",
    36868: "Date/time digitized",
    37510: "User comment",
    40091: "Windows title",
    40092: "Windows comment",
    40093: "Windows author",
    40094: "Windows keywords",
    40095: "Windows subject",
    40965: "Interoperability metadata",
    700: "XMP",
    34675: "ICC color profile",
    274: "Orientation",
}


class ImageCleanError(RuntimeError):
    """A user-presentable image processing error."""


# ---------------------------------------------------------------------------
# Shared EXIF helper
# ---------------------------------------------------------------------------


def exif_orientation_from_tiff(tiff: bytes | None) -> int:
    """Read the EXIF orientation tag (0x0112) from a TIFF-structured EXIF blob."""
    if not tiff or len(tiff) < 8:
        return 1
    if tiff[:2] == b"II":
        endian = "<"
    elif tiff[:2] == b"MM":
        endian = ">"
    else:
        return 1
    try:
        magic = struct.unpack(endian + "H", tiff[2:4])[0]
        if magic != 42:
            return 1
        ifd_offset = struct.unpack(endian + "I", tiff[4:8])[0]
        if ifd_offset + 2 > len(tiff):
            return 1
        count = struct.unpack(endian + "H", tiff[ifd_offset : ifd_offset + 2])[0]
        for index in range(count):
            entry = ifd_offset + 2 + index * 12
            if entry + 12 > len(tiff):
                break
            tag, typ, entry_count = struct.unpack(endian + "HHI", tiff[entry : entry + 8])
            if tag != 0x0112:
                continue
            if typ == 3 and entry_count >= 1:
                return int(struct.unpack(endian + "H", tiff[entry + 8 : entry + 10])[0])
            if typ == 4 and entry_count >= 1:
                return int(struct.unpack(endian + "I", tiff[entry + 8 : entry + 12])[0])
    except (struct.error, IndexError):
        return 1
    return 1


# ---------------------------------------------------------------------------
# JPEG parsing
# ---------------------------------------------------------------------------


@dataclass
class JpegSegment:
    marker: int
    raw: bytes
    payload: bytes | None = None
    entropy: bool = False


def parse_jpeg(data: bytes) -> tuple[list[JpegSegment], bytes]:
    """Split a JPEG into marker segments (and entropy blobs) plus trailing bytes."""
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        raise ImageCleanError("Not a valid JPEG file (missing SOI marker).")
    segments: list[JpegSegment] = []
    pos = 2
    trailing = b""
    saw_eoi = False
    while pos < len(data):
        if data[pos] != 0xFF:
            raise ImageCleanError("Invalid JPEG structure (expected a marker).")
        start = pos
        while pos < len(data) and data[pos] == 0xFF:
            pos += 1
        if pos >= len(data):
            break
        marker = data[pos]
        pos += 1
        if marker == 0xD9:
            segments.append(JpegSegment(marker, data[start:pos]))
            trailing = data[pos:]
            saw_eoi = True
            break
        if marker in JPEG_STANDALONE_MARKERS:
            segments.append(JpegSegment(marker, data[start:pos]))
            continue
        if pos + 2 > len(data):
            raise ImageCleanError("Truncated JPEG segment.")
        length = struct.unpack(">H", data[pos : pos + 2])[0]
        if length < 2 or pos + length > len(data):
            raise ImageCleanError("Invalid JPEG segment length.")
        seg_end = pos + length
        payload = data[pos + 2 : seg_end]
        segments.append(JpegSegment(marker, data[start:seg_end], payload))
        pos = seg_end
        if marker == 0xDA:  # Start of Scan: copy entropy-coded data verbatim
            ent_start = pos
            while pos < len(data):
                if data[pos] != 0xFF:
                    pos += 1
                    continue
                nxt = pos + 1
                while nxt < len(data) and data[nxt] == 0xFF:
                    nxt += 1
                if nxt >= len(data):
                    pos = nxt
                    break
                following = data[nxt]
                if following == 0x00 or 0xD0 <= following <= 0xD7:
                    pos = nxt + 1
                    continue
                break
            if pos > ent_start:
                segments.append(JpegSegment(-1, data[ent_start:pos], entropy=True))
    if not saw_eoi:
        raise ImageCleanError("JPEG is truncated (missing EOI marker).")
    return segments, trailing


def _jpeg_component_count(segments: list[JpegSegment]) -> int | None:
    """Return the component count from the first SOF segment, or None."""
    for seg in segments:
        if seg.marker in JPEG_SOF_MARKERS and seg.payload and len(seg.payload) >= 6:
            return int(seg.payload[5])
    return None


def _is_canonical_adobe(seg: JpegSegment, components: int | None) -> bool:
    """Only the exact four-component CMYK/YCCK Adobe color marker is allowed.

    Payload layout: ``Adobe`` + version(2 BE) + flags0(2 BE) + flags1(2 BE) +
    transform(1). Anything else can carry arbitrary data and is metadata.
    """
    payload = seg.payload or b""
    if seg.marker != 0xEE or len(payload) != 12 or payload[:5] != b"Adobe":
        return False
    if components != 4:
        return False
    version = int.from_bytes(payload[5:7], "big")
    flags0 = int.from_bytes(payload[7:9], "big")
    flags1 = int.from_bytes(payload[9:11], "big")
    transform = payload[11]
    return version == 100 and flags0 == 0 and flags1 == 0 and transform in (0, 2)


def jpeg_metadata_names(segments: list[JpegSegment]) -> list[str]:
    names: list[str] = []
    components = _jpeg_component_count(segments)
    for seg in segments:
        marker = seg.marker
        if marker == -1:
            continue
        label: str | None = None
        payload = seg.payload or b""
        if marker == 0xE0:
            label = "JFIF header"
        elif marker == 0xE1:
            if payload.startswith(b"Exif\x00\x00"):
                label = "EXIF (GPS/camera/timestamps)"
            elif payload.startswith(b"http://ns.adobe.com/xap/1.0/"):
                label = "XMP"
            elif payload.startswith(b"http://ns.adobe.com/xmp/extension/"):
                label = "Extended XMP"
            else:
                label = "APP1 metadata"
        elif marker == 0xE2:
            if payload.startswith(b"ICC_PROFILE\x00"):
                label = "ICC color profile"
            elif payload.startswith(b"MPF\x00"):
                label = "MPF (extra images)"
            elif payload.startswith(b"FPXR\x00"):
                label = "FlashPix metadata"
            else:
                label = "APP2 metadata"
        elif marker == 0xED:
            label = "IPTC/Photoshop metadata" if payload.startswith(b"Photoshop 3.0") else "APP13 metadata"
        elif marker == 0xEE:
            # Canonical 12-byte Adobe APP14 is kept only for four-component
            # CMYK/YCCK JPEGs; all other APP14 payloads are metadata.
            if not _is_canonical_adobe(seg, components):
                label = "Adobe APP14"
        elif marker == 0xFE:
            label = "Comment"
        elif 0xE0 <= marker <= 0xEF:
            label = f"APP{marker - 0xE0} metadata"
        if label and label not in names:
            names.append(label)
    return names


def jpeg_exif_orientation(segments: list[JpegSegment]) -> int:
    for seg in segments:
        if seg.marker == 0xE1 and (seg.payload or b"").startswith(b"Exif\x00\x00"):
            return exif_orientation_from_tiff((seg.payload or b"")[6:])
    return 1


def _jpegtran_transform(jpegtran: str, data: bytes, orientation: int) -> bytes | None:
    """Losslessly transform a JPEG in memory (stdin -> stdout, no temp copy on disk)."""
    flags = {
        2: ["-flip", "horizontal"],
        3: ["-rotate", "180"],
        4: ["-flip", "vertical"],
        5: ["-transpose"],
        6: ["-rotate", "90"],
        7: ["-transverse"],
        8: ["-rotate", "270"],
    }.get(orientation)
    if not flags:
        return None
    try:
        proc = subprocess.run(
            [jpegtran, "-copy", "none", "-perfect", *flags],
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=60,
            start_new_session=True,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode == 0 and proc.stdout:
        return proc.stdout
    return None


# ---------------------------------------------------------------------------
# PNG parsing
# ---------------------------------------------------------------------------


@dataclass
class PngChunk:
    ctype: bytes
    raw: bytes
    payload: bytes


def parse_png(data: bytes) -> tuple[list[PngChunk], bytes]:
    if not data.startswith(PNG_SIGNATURE):
        raise ImageCleanError("Not a valid PNG file.")
    pos = 8
    chunks: list[PngChunk] = []
    trailing = b""
    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8]
        end = pos + 12 + length
        if end > len(data):
            raise ImageCleanError("Truncated PNG chunk.")
        chunks.append(PngChunk(ctype, data[pos:end], data[pos + 8 : pos + 8 + length]))
        pos = end
        if ctype == b"IEND":
            trailing = data[pos:]
            break
    if not chunks or chunks[-1].ctype != b"IEND":
        raise ImageCleanError("PNG file has no IEND chunk.")
    return chunks, trailing


def png_metadata_names(chunks: list[PngChunk]) -> list[str]:
    names: list[str] = []
    mapping = {
        b"eXIf": "EXIF (GPS/camera/timestamps)",
        b"tEXt": "PNG text metadata",
        b"zTXt": "PNG compressed text metadata",
        b"iTXt": "PNG international text metadata",
        b"iCCP": "ICC color profile",
        b"tIME": "Timestamp",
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
    }
    for chunk in chunks:
        if chunk.ctype in PNG_KEEP_CHUNKS:
            continue
        label = mapping.get(chunk.ctype)
        if label is None:
            label = f"PNG {chunk.ctype.decode('latin-1', 'replace')} chunk"
        if label not in names:
            names.append(label)
    return names


def png_exif_orientation(chunks: list[PngChunk]) -> int:
    for chunk in chunks:
        if chunk.ctype == b"eXIf":
            return exif_orientation_from_tiff(chunk.payload)
    return 1


# ---------------------------------------------------------------------------
# WebP parsing
# ---------------------------------------------------------------------------


@dataclass
class WebPChunk:
    fourcc: bytes
    payload: bytes


def parse_webp(data: bytes) -> tuple[list[WebPChunk], bytes]:
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        raise ImageCleanError("Not a valid WebP file.")
    riff_size = struct.unpack("<I", data[4:8])[0]
    declared_end = 8 + riff_size
    if declared_end < 12:
        raise ImageCleanError("Invalid WebP RIFF size.")
    if declared_end > len(data):
        raise ImageCleanError("Truncated WebP RIFF payload (declared size exceeds file).")
    limit = declared_end
    trailing = data[declared_end:] if declared_end < len(data) else b""
    chunks: list[WebPChunk] = []
    pos = 12
    while pos < limit:
        if pos + 8 > limit:
            raise ImageCleanError("Truncated WebP chunk header.")
        fourcc = data[pos : pos + 4]
        size = struct.unpack("<I", data[pos + 4 : pos + 8])[0]
        end = pos + 8 + size
        if end > limit:
            raise ImageCleanError("Truncated WebP chunk.")
        chunks.append(WebPChunk(fourcc, data[pos + 8 : end]))
        next_pos = end + (size & 1)
        if next_pos > limit:
            raise ImageCleanError("Truncated WebP chunk padding.")
        pos = next_pos
    if pos != limit:
        raise ImageCleanError("Malformed WebP RIFF chunk layout.")
    return chunks, trailing


def _webp_exif_bytes(payload: bytes) -> bytes:
    return payload[6:] if payload.startswith(b"Exif\x00\x00") else payload


def webp_metadata_names(chunks: list[WebPChunk]) -> list[str]:
    names: list[str] = []
    for chunk in chunks:
        label: str | None = None
        if chunk.fourcc == b"EXIF":
            label = "EXIF (GPS/camera/timestamps)"
        elif chunk.fourcc == b"XMP ":
            label = "XMP"
        elif chunk.fourcc == b"ICCP":
            label = "ICC color profile"
        elif chunk.fourcc not in WEBP_KEEP_CHUNKS:
            label = f"WebP {chunk.fourcc.decode('latin-1', 'replace')} chunk"
        if label and label not in names:
            names.append(label)
    for chunk in chunks:
        if chunk.fourcc == b"VP8X" and len(chunk.payload) >= 1:
            flags = chunk.payload[0]
            if flags & 0x20 and "ICC color profile" not in names:
                names.append("ICC color profile")
            if flags & 0x08 and "EXIF (GPS/camera/timestamps)" not in names:
                names.append("EXIF (GPS/camera/timestamps)")
            if flags & 0x04 and "XMP" not in names:
                names.append("XMP")
    return names


def webp_orientation(chunks: list[WebPChunk]) -> int:
    for chunk in chunks:
        if chunk.fourcc == b"EXIF":
            return exif_orientation_from_tiff(_webp_exif_bytes(chunk.payload))
    return 1


# ---------------------------------------------------------------------------
# Pillow-backed inspection and re-encoding
# ---------------------------------------------------------------------------


def _format_for_extension(ext: str) -> str:
    ext = ext.lower()
    if ext in JPEG_EXTENSIONS:
        return "JPEG"
    return {
        ".png": "PNG",
        ".webp": "WEBP",
        ".tif": "TIFF",
        ".tiff": "TIFF",
        ".bmp": "BMP",
        ".gif": "GIF",
        ".heic": "HEIF",
        ".heif": "HEIF",
        ".avif": "AVIF",
    }.get(ext, "")


def _fresh_copy(frame: Image.Image) -> Image.Image:
    """Return a copy with no EXIF/info metadata attached."""
    fresh = frame.copy()
    fresh.info = {}
    try:
        fresh.getexif().clear()
    except Exception:
        pass
    return fresh


def _has_trailing_data(path: Path) -> bool:
    """Detect appended bytes for formats with a simple self-declared length."""
    ext = path.suffix.lower()
    try:
        data = _read_limited(path)
    except (OSError, ImageCleanError):
        return False
    if ext == ".bmp":
        if len(data) < 6:
            return False
        declared = int.from_bytes(data[2:6], "little")
        return 0 < declared < len(data)
    if ext in (".avif", ".heic", ".heif"):
        pos = 0
        total = len(data)
        while pos + 8 <= total:
            size = int.from_bytes(data[pos : pos + 4], "big")
            header = 8
            if size == 1:
                if pos + 16 > total:
                    break
                size = int.from_bytes(data[pos + 8 : pos + 16], "big")
                header = 16
            elif size == 0:
                size = total - pos
            if size < header or pos + size > total:
                break
            pos += size
        return pos < total
    return False


def _pillow_metadata_names(path: Path) -> list[str]:
    names: list[str] = []
    try:
        with Image.open(path) as im:
            info = im.info
            if info.get("exif") or len(im.getexif()):
                names.append("EXIF (GPS/camera/timestamps)")
            if info.get("xmp") or info.get("XML:com.adobe.xmp"):
                names.append("XMP")
            if info.get("icc_profile"):
                names.append("ICC color profile")
            if info.get("comment"):
                names.append("Comment")
            if info.get("photoshop"):
                names.append("IPTC/Photoshop metadata")
            if info.get("adobe"):
                names.append("Adobe APP14")
            if info.get("dpi"):
                names.append("Pixel density")
            if _has_trailing_data(path):
                names.append("Trailing data after image")
            tags = getattr(im, "tag_v2", None)
            if tags is not None:
                for tag, label in TIFF_FORBIDDEN_TAGS.items():
                    if tag in tags and label not in names:
                        names.append(label)
            # TIFF sub-IFDs may not appear in tag_v2 until accessed.
            try:
                exif = im.getexif()
                for tag_id, label in ((0x8769, "EXIF"), (0x8825, "GPS"), (0xA005, "Interoperability metadata")):
                    if tag_id in exif and label not in names:
                        names.append(label)
                gps = exif.get_ifd(0x8825) if hasattr(exif, "get_ifd") else {}
                if gps and "GPS" not in names:
                    names.append("GPS")
                exif_ifd = exif.get_ifd(0x8769) if hasattr(exif, "get_ifd") else {}
                if exif_ifd and "EXIF" not in names:
                    names.append("EXIF")
            except Exception:
                pass
    except Exception:
        return names
    # Remove duplicates while preserving order (Pillow info and TIFF tags overlap).
    return list(dict.fromkeys(names))


def _xmp_orientation(xmp: bytes) -> int:
    """Extract tiff:Orientation/exif:Orientation from an XMP packet."""
    match = re.search(rb"(?:tiff:Orientation|exif:Orientation)[^0-9]{0,24}([1-8])", xmp or b"", re.IGNORECASE)
    return int(match.group(1)) if match else 1


_MAX_TEXT_DECOMPRESSED = 4 * 1024 * 1024


def _safe_zlib_decompress(data: bytes, max_size: int = _MAX_TEXT_DECOMPRESSED) -> bytes | None:
    """Bounded zlib decompression to prevent PNG text-chunk zip bombs."""
    try:
        obj = zlib.decompressobj()
        out = obj.decompress(data, max_size + 1)
        if len(out) > max_size or obj.unconsumed_tail:
            return None
        tail = obj.flush(max_size + 1 - len(out))
        if len(out) + len(tail) > max_size:
            return None
        return out + tail
    except Exception:
        return None


def _png_text_payload(chunk: "PngChunk") -> tuple[str, bytes] | None:
    payload = chunk.payload
    try:
        if chunk.ctype == b"tEXt":
            keyword, _, text = payload.partition(b"\x00")
            return keyword.decode("latin1", "replace"), text
        if chunk.ctype == b"zTXt":
            keyword, _, rest = payload.partition(b"\x00")
            if not rest:
                return None
            text = _safe_zlib_decompress(rest[1:])
            if text is None:
                return None
            return keyword.decode("latin1", "replace"), text
        if chunk.ctype == b"iTXt":
            keyword, _, rest = payload.partition(b"\x00")
            if len(rest) < 2:
                return None
            compressed = rest[0] == 1
            rest = rest[2:]
            _lang, _, rest = rest.partition(b"\x00")
            _translated, _, text = rest.partition(b"\x00")
            if compressed:
                text = _safe_zlib_decompress(text)
                if text is None:
                    return None
            return keyword.decode("latin1", "replace"), text
    except Exception:
        return None
    return None


def png_xmp_orientation(chunks: list["PngChunk"]) -> int:
    for chunk in chunks:
        if chunk.ctype not in (b"tEXt", b"zTXt", b"iTXt"):
            continue
        parsed = _png_text_payload(chunk)
        if parsed is None:
            continue
        keyword, text = parsed
        if keyword.lower() == "xml:com.adobe.xmp":
            orientation = _xmp_orientation(text)
            if orientation > 1:
                return orientation
    return 1


def webp_xmp_orientation(chunks: list["WebPChunk"]) -> int:
    for chunk in chunks:
        if chunk.fourcc == b"XMP ":
            orientation = _xmp_orientation(chunk.payload)
            if orientation > 1:
                return orientation
    return 1


def jpeg_xmp_orientation(segments: list["JpegSegment"]) -> int:
    prefix = b"http://ns.adobe.com/xap/1.0/\x00"
    for seg in segments:
        if seg.marker == 0xE1 and (seg.payload or b"").startswith(prefix):
            orientation = _xmp_orientation((seg.payload or b"")[len(prefix):])
            if orientation > 1:
                return orientation
    return 1


def _apply_orientation(frame: Image.Image, orientation: int) -> Image.Image:
    if orientation == 2:
        return frame.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
    if orientation == 3:
        return frame.transpose(Image.Transpose.ROTATE_180)
    if orientation == 4:
        return frame.transpose(Image.Transpose.FLIP_TOP_BOTTOM)
    if orientation == 5:
        return frame.transpose(Image.Transpose.TRANSPOSE)
    if orientation == 6:
        return frame.transpose(Image.Transpose.ROTATE_270)
    if orientation == 7:
        return frame.transpose(Image.Transpose.TRANSVERSE)
    if orientation == 8:
        return frame.transpose(Image.Transpose.ROTATE_90)
    return frame


def _mode_bytes_per_pixel(mode: str) -> int:
    return {
        "1": 1,
        "L": 1,
        "P": 1,
        "PA": 2,
        "La": 2,
        "RGB": 3,
        "YCbCr": 3,
        "LAB": 3,
        "HSV": 3,
        "RGBA": 4,
        "CMYK": 4,
        "I": 4,
        "F": 4,
    }.get(mode, 4)


def _check_frame_budget(im: Image.Image) -> int:
    """Check frame count and decoded-memory estimate before loading pixels."""
    try:
        frame_count = max(1, int(getattr(im, "n_frames", 1) or 1))
    except Exception:
        frame_count = 1
    width, height = im.size
    pixels = frame_count * width * height
    if pixels > MAX_MULTIFRAME_PIXELS:
        raise ImageCleanError(
            "Image is too large (multi-frame memory limit: "
            f"{MAX_MULTIFRAME_PIXELS // 1_000_000} megapixels total)."
        )
    # Account for the decoded frame plus at least one copy/conversion buffer.
    bpp = max(4, _mode_bytes_per_pixel(im.mode))
    estimated = pixels * bpp * 2
    if estimated > MAX_IMAGE_MEMORY_BYTES:
        raise ImageCleanError(
            "Image is too large for the in-memory cleaning budget."
        )
    return frame_count


def _load_frames(im: Image.Image, *, force_rgba: bool = False, orientation_override: int | None = None) -> tuple[list[Image.Image], list[int], int]:
    _check_frame_budget(im)
    frame_count = max(1, int(getattr(im, "n_frames", 1) or 1))
    frames: list[Image.Image] = []
    durations: list[int] = []
    for index in range(frame_count):
        im.seek(index)
        duration = int(im.info.get("duration", 100) or 100)
        durations.append(duration)
        frame = im.copy()
        if force_rgba:
            frame = frame.convert("RGBA")
        elif frame.mode == "P" and "transparency" in frame.info:
            frame = frame.convert("RGBA")
        if orientation_override and orientation_override > 1:
            # Use the explicit orientation (for example XMP-only) as the single
            # source of truth; Pillow 13's exif_transpose can also read XMP.
            frame = _apply_orientation(frame, orientation_override)
        else:
            try:
                frame = ImageOps.exif_transpose(frame)
            except Exception:
                pass
        frames.append(_fresh_copy(frame))
    loop = int(im.info.get("loop", 0) or 0)
    return frames, durations, loop


def _iter_tiff_pages(pages):
    for page in pages:
        yield page
        sub_pages = getattr(page, "pages", None)
        if sub_pages:
            yield from _iter_tiff_pages(sub_pages)


def _raw_metadata_names(path: Path) -> list[str]:
    """Report the RAW/DNG metadata categories present in a camera raw file."""
    names: list[str] = []
    has_preview = False
    tag_names: set[str] = set()
    try:
        import tifffile

        with tifffile.TiffFile(path) as tif:
            for page in _iter_tiff_pages(tif.pages):
                page_tags = {tag.name: tag.value for tag in page.tags.values()}
                tag_names.update(page_tags)
                subfile_type = page_tags.get("NewSubfileType")
                if subfile_type not in (None, 0):
                    has_preview = True
                if any(key in page_tags for key in ("PreviewImage", "ThumbnailImage", "JpgFromRaw", "OtherImage")):
                    has_preview = True
    except Exception:
        tag_names = set()

    def add(label: str) -> None:
        if label not in names:
            names.append(label)

    if "OriginalRawFileName" in tag_names:
        add("Original raw file name")
    if any(k in tag_names for k in ("PreviewApplicationName", "PreviewApplicationVersion", "PreviewApplicationDate", "PreviewDateTime")):
        add("Preview/editing application info")
    if any(k in tag_names for k in ("AsShotProfileName", "ProfileName")):
        add("Camera profile name")
    if any(k in tag_names for k in ("RawImageDigest", "NewRawImageDigest", "OriginalRawFileDigest")):
        add("Raw image digest")
    if any(k in tag_names for k in ("OpcodeList", "OpcodeList1", "OpcodeList2", "OpcodeList3")):
        add("DNG opcode edit history")
    if any(k in tag_names for k in ("MakerNote", "MakerNotes", "DNGPrivateData")):
        add("MakerNotes (vendor camera metadata)")
    if has_preview:
        add("Embedded preview image")
    if any(k in tag_names for k in ("Make", "Model", "UniqueCameraModel")):
        add("Camera make/model")
    if any(k in tag_names for k in ("CameraSerialNumber", "LensInfo", "LensModel")):
        add("Camera/lens identifiers")
    if any(k in tag_names for k in ("Software", "DateTime")):
        add("Software/timestamps")
    if "XMP" in tag_names:
        add("XMP metadata")
    if any(k in tag_names for k in ("Artist", "Copyright", "ImageDescription", "CameraOwnerName")):
        add("Author/owner metadata")
    if any(k in tag_names for k in ("ExifTag", "GPSInfo", "GPSLatitude", "GPSLongitude")):
        add("EXIF/GPS metadata")
    if not names:
        add("RAW/DNG metadata (MakerNotes, DNG tags, embedded preview)")
    return names


def _clean_raw_to_jpeg(source: Path, tmp_out: Path) -> None:
    """Decode a camera RAW/DNG with LibRaw and write a clean 8-bit sRGB JPEG."""
    try:
        import numpy as np
        import rawpy
    except Exception as exc:  # pragma: no cover - depends on optional wheels
        raise ImageCleanError("RAW/DNG support requires the 'rawpy' and 'numpy' packages.") from exc
    try:
        with rawpy.imread(str(source)) as raw:
            sizes = raw.sizes
            if sizes.width * sizes.height > 150_000_000:
                raise ImageCleanError("RAW image is too large (limit: 150 megapixels).")
            rgb = raw.postprocess(use_camera_wb=True, output_bps=8)
    except Exception as exc:
        raise ImageCleanError(f"Could not decode RAW/DNG file: {exc}") from exc
    if getattr(rgb, "ndim", 0) != 3 or rgb.shape[2] != 3:
        raise ImageCleanError("RAW decoder returned an unsupported image layout.")
    image = Image.fromarray(np.ascontiguousarray(rgb))
    image.save(tmp_out, format="JPEG", quality=95, optimize=True, subsampling=0)
    # Pillow adds a JFIF APP0 segment; strip it so the JPEG has no APP/COM markers.
    tmp_out.write_bytes(_strip_jpeg_bytes(tmp_out.read_bytes()))


def _pillow_clean_to(source: Path | bytes, tmp_out: Path, fmt: str, *, force_rgba: bool = False, orientation_override: int | None = None) -> None:
    """Re-encode an image through Pillow with all metadata dropped."""
    if fmt == "HEIF" and not HEIF_AVAILABLE:
        raise ImageCleanError("HEIC/HEIF support requires the 'pillow-heif' package.")
    if isinstance(source, Path):
        _check_input_size(source)
    elif len(source) > MAX_IMAGE_INPUT_BYTES:
        raise ImageCleanError(
            f"Image is too large (limit: {MAX_IMAGE_INPUT_BYTES // (1024 * 1024)} MB compressed input)."
        )
    try:
        source_obj = io.BytesIO(source) if isinstance(source, (bytes, bytearray)) else source
        with Image.open(source_obj) as im:
            # Check frame metadata before decoding pixels so hostile inputs are
            # rejected before any large allocation happens.
            _check_frame_budget(im)
            im.load()
            frames, durations, loop = _load_frames(im, force_rgba=force_rgba, orientation_override=orientation_override)
    except ImageCleanError:
        raise
    except (UnidentifiedImageError, OSError) as exc:
        raise ImageCleanError(f"Could not decode image: {exc}") from exc
    if not frames:
        raise ImageCleanError("Image contains no frames.")

    first = frames[0]
    rest = frames[1:]
    if fmt == "JPEG":
        first.save(tmp_out, format="JPEG", quality=95, optimize=True, subsampling=0)
    elif fmt == "PNG":
        if rest:
            first.save(
                tmp_out,
                format="PNG",
                save_all=True,
                append_images=rest,
                duration=durations,
                loop=loop,
                disposal=1,
            )
        else:
            first.save(tmp_out, format="PNG", optimize=False)
    elif fmt == "WEBP":
        if rest:
            first.save(
                tmp_out,
                format="WEBP",
                save_all=True,
                append_images=rest,
                lossless=True,
                quality=100,
                method=4,
                duration=durations,
                loop=loop,
            )
        else:
            first.save(tmp_out, format="WEBP", lossless=True, quality=100, method=6)
    elif fmt == "TIFF":
        converted: list[Image.Image] = []
        for frame in frames:
            if frame.mode in ("P", "CMYK", "YCbCr", "PA"):
                frame = frame.convert("RGBA" if frame.mode in ("P", "PA") else "RGB")
            converted.append(frame)
        compression = "group4" if converted[0].mode == "1" else "tiff_lzw"
        if rest:
            converted[0].save(
                tmp_out,
                format="TIFF",
                save_all=True,
                append_images=converted[1:],
                compression=compression,
                tiffinfo={},
            )
        else:
            converted[0].save(tmp_out, format="TIFF", compression=compression, tiffinfo={})
    elif fmt == "BMP":
        frame = first
        if frame.mode not in ("1", "L", "P", "RGB", "RGBA"):
            frame = frame.convert("RGBA" if "A" in frame.mode else "RGB")
        frame.save(tmp_out, format="BMP")
    elif fmt == "GIF":
        gif_frames = [f.convert("RGBA") if f.mode != "RGBA" else f for f in frames]
        if len(gif_frames) > 1:
            gif_frames[0].save(
                tmp_out,
                format="GIF",
                save_all=True,
                append_images=gif_frames[1:],
                duration=durations,
                loop=loop,
                disposal=2,
                optimize=False,
            )
        else:
            gif_frames[0].save(tmp_out, format="GIF", optimize=False)
    elif fmt == "AVIF":
        first.save(tmp_out, format="AVIF", quality=90)
    elif fmt == "HEIF":
        first.save(tmp_out, format="HEIF", quality=95)
    else:
        raise ImageCleanError(f"Unsupported image format: {fmt}")


# ---------------------------------------------------------------------------
# Per-format cleaners
# ---------------------------------------------------------------------------


def _strip_jpeg_bytes(data: bytes) -> bytes:
    """Remove APPn/COM segments and trailing bytes without touching pixel data.

    The fixed 12-byte Adobe APP14 color-transform marker is preserved only for
    CMYK/YCCK (four-component) JPEGs, where dropping it would corrupt colors.
    It contains no user data; all other or duplicate APP14 markers are removed.
    """
    segments, _ = parse_jpeg(data)
    components = _jpeg_component_count(segments)
    output = bytearray(b"\xff\xd8")
    preserved_app14 = False
    for seg in segments:
        if seg.entropy:
            output += seg.raw
            continue
        if seg.marker == 0xD9:
            output += seg.raw
            continue
        if seg.marker in JPEG_REMOVABLE_MARKERS:
            if not preserved_app14 and _is_canonical_adobe(seg, components):
                output += seg.raw
                preserved_app14 = True
            continue
        output += seg.raw
    return bytes(output)


def _clean_jpeg(source: Path, tmp_out: Path) -> tuple[list[str], str]:
    data = _read_limited(source)
    # Strip any leading junk before the SOI marker (FF D8).
    soi = data.find(b"\xff\xd8")
    leading_len = soi if soi > 0 else 0
    if leading_len:
        data = data[soi:]
    segments, trailing = parse_jpeg(data)
    names = jpeg_metadata_names(segments)
    if leading_len:
        names.append("Leading data before SOI")
    if trailing:
        names.append("Trailing data after image")
    exif_orientation = jpeg_exif_orientation(segments)
    orientation = exif_orientation
    if orientation == 1:
        orientation = jpeg_xmp_orientation(segments)
    working = data
    method = "lossless"
    if orientation != 1:
        jpegtran = jpegtran_path()
        try:
            rotated = _jpegtran_transform(jpegtran, data, orientation) if jpegtran else None
        except Exception:
            rotated = None
        if rotated is not None:
            working = rotated
            method = "lossless-rotate"
        else:
            # No jpegtran (or image is not MCU-aligned): physically rotate through
            # Pillow, then strip the JFIF/APPn headers Pillow adds on save.
            _pillow_clean_to(
                data if leading_len else source,
                tmp_out,
                "JPEG",
                orientation_override=(orientation if exif_orientation == 1 else None),
            )
            tmp_out.write_bytes(_strip_jpeg_bytes(tmp_out.read_bytes()))
            return names, "reencoded"

    tmp_out.write_bytes(_strip_jpeg_bytes(working))
    return names, method


def _clean_png(source: Path, tmp_out: Path) -> tuple[list[str], str]:
    data = _read_limited(source)
    chunks, trailing = parse_png(data)
    names = png_metadata_names(chunks)
    if trailing:
        names.append("Trailing data after image")
    exif_orientation = png_exif_orientation(chunks)
    orientation = exif_orientation
    if orientation == 1:
        orientation = png_xmp_orientation(chunks)
    if orientation != 1:
        _pillow_clean_to(
            source,
            tmp_out,
            "PNG",
            orientation_override=(orientation if exif_orientation == 1 else None),
        )
        return names, "reencoded"
    for chunk in chunks:
        if chunk.ctype not in PNG_KEEP_CHUNKS and not (chunk.ctype[0] & 0x20):
            # Unknown critical chunk: re-encode through Pillow instead of dropping it.
            _pillow_clean_to(source, tmp_out, "PNG")
            return names, "reencoded"
    output = bytearray(PNG_SIGNATURE)
    for chunk in chunks:
        if chunk.ctype in PNG_KEEP_CHUNKS:
            output += chunk.raw
    tmp_out.write_bytes(bytes(output))
    return names, "lossless"


def _clean_webp(source: Path, tmp_out: Path) -> tuple[list[str], str]:
    data = _read_limited(source)
    chunks, trailing = parse_webp(data)
    names = webp_metadata_names(chunks)
    if trailing:
        names.append("Trailing data after image")
    exif_orientation = webp_orientation(chunks)
    orientation = exif_orientation
    if orientation == 1:
        orientation = webp_xmp_orientation(chunks)
    if orientation != 1:
        _pillow_clean_to(
            source,
            tmp_out,
            "WEBP",
            orientation_override=(orientation if exif_orientation == 1 else None),
        )
        return names, "reencoded"

    kept: list[tuple[bytes, bytes]] = []
    for chunk in chunks:
        if chunk.fourcc not in WEBP_KEEP_CHUNKS:
            continue
        payload = chunk.payload
        if chunk.fourcc == b"VP8X" and len(payload) >= 1:
            flags = payload[0] & WEBP_FEATURE_FLAGS
            payload = bytes([flags]) + payload[1:]
        kept.append((chunk.fourcc, payload))

    output = bytearray(b"RIFF\x00\x00\x00\x00WEBP")
    for fourcc, payload in kept:
        output += fourcc
        output += struct.pack("<I", len(payload))
        output += payload
        if len(payload) & 1:
            output += b"\x00"
    output[4:8] = struct.pack("<I", len(output) - 8)
    tmp_out.write_bytes(bytes(output))
    return names, "lossless"


def inspect_image_metadata(path: str | Path) -> list[str]:
    """Return friendly names of embedded metadata blocks found in an image."""
    path = Path(path)
    ext = path.suffix.lower()
    _check_input_size(path)
    if ext in RAW_EXTENSIONS:
        return _raw_metadata_names(path)
    try:
        data = _read_limited(path)
        if ext in JPEG_EXTENSIONS:
            soi = data.find(b"\xff\xd8")
            leading = data[:soi] if soi > 0 else b""
            jpeg_data = data[soi:] if soi > 0 else data
            segments, trailing = parse_jpeg(jpeg_data)
            names = jpeg_metadata_names(segments)
            if leading:
                names.append("Leading data before SOI")
            if trailing:
                names.append("Trailing data after image")
            return names
        if ext == ".png":
            chunks, trailing = parse_png(data)
            names = png_metadata_names(chunks)
            if trailing:
                names.append("Trailing data after image")
            return names
        if ext == ".webp":
            chunks, trailing = parse_webp(data)
            names = webp_metadata_names(chunks)
            if trailing:
                names.append("Trailing data after image")
            return names
        return _pillow_metadata_names(path)
    except Exception:
        return _pillow_metadata_names(path)


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------


def _gif_trailer_end(data: bytes) -> int | None:
    """Return the byte offset just after the GIF trailer, or None if malformed."""
    if len(data) < 13 or data[:6] not in (b"GIF87a", b"GIF89a"):
        return None
    packed = data[10]
    pos = 13
    if packed & 0x80:
        pos += 3 * (1 << ((packed & 0x07) + 1))
    total = len(data)

    def skip_sub_blocks(pos: int) -> int | None:
        while True:
            if pos >= total:
                return None
            size = data[pos]
            pos += 1
            if size == 0:
                return pos
            pos += size
            if pos > total:
                return None

    while pos < total:
        marker = data[pos]
        if marker == 0x3B:
            return pos + 1
        if marker == 0x21:
            if pos + 2 > total:
                return None
            pos = skip_sub_blocks(pos + 2)
            if pos is None:
                return None
            continue
        if marker == 0x2C:
            if pos + 10 > total:
                return None
            img_packed = data[pos + 9]
            pos += 10
            if img_packed & 0x80:
                pos += 3 * (1 << ((img_packed & 0x07) + 1))
            pos += 1  # LZW minimum code size
            pos = skip_sub_blocks(pos)
            if pos is None:
                return None
            continue
        return None
    return None


def verify_image(path: str | Path) -> VerificationReport:
    """Independently audit a cleaned image for residual metadata."""
    path = Path(path)
    ext = path.suffix.lower()
    issues: list[str] = []
    checks: dict[str, object] = {"format": _format_for_extension(ext) or ext}
    try:
        _check_input_size(path)
        data = _read_limited(path)
        if ext in JPEG_EXTENSIONS:
            soi = data.find(b"\xff\xd8")
            if soi > 0:
                issues.append(f"{soi} leading byte(s) before SOI remain")
                data = data[soi:]
            segments, trailing = parse_jpeg(data)
            # APPn markers are E0-EF; JPEG_REMOVABLE_MARKERS covers them plus COM.
            # Only one exact four-component Adobe color marker may remain.
            components = _jpeg_component_count(segments)
            canonical = [
                s
                for s in segments
                if s.marker != -1 and s.marker in JPEG_REMOVABLE_MARKERS and _is_canonical_adobe(s, components)
            ]
            bad = [
                s
                for s in segments
                if s.marker != -1
                and s.marker in JPEG_REMOVABLE_MARKERS
                and not _is_canonical_adobe(s, components)
            ]
            if bad:
                issues.append(f"{len(bad)} APP/COM metadata segment(s) remain")
            if len(canonical) > 1:
                issues.append("Multiple Adobe APP14 color markers remain")
            if trailing:
                issues.append(f"{len(trailing)} trailing byte(s) after EOI remain")
            if not any(s.marker == 0xD9 for s in segments):
                issues.append("JPEG has no EOI marker")
            checks["app_segments_removed"] = not bad and len(canonical) <= 1
            checks["trailing_bytes_removed"] = not trailing
            with Image.open(path) as im:
                im.load()
                if len(im.getexif()):
                    issues.append("EXIF tags are still readable")
                checks["exif_absent"] = not len(im.getexif())
        elif ext == ".png":
            chunks, trailing = parse_png(data)
            extras = [c.ctype.decode("latin-1", "replace") for c in chunks if c.ctype not in PNG_KEEP_CHUNKS]
            if extras:
                issues.append("Non-image PNG chunk(s) remain: " + ", ".join(sorted(set(extras))))
            if trailing:
                issues.append(f"{len(trailing)} trailing byte(s) after IEND remain")
            checks["metadata_chunks_removed"] = not extras
            checks["trailing_bytes_removed"] = not trailing
            with Image.open(path) as im:
                im.verify()
            with Image.open(path) as im:
                im.load()
                if len(im.getexif()):
                    issues.append("EXIF tags are still readable")
                checks["exif_absent"] = not len(im.getexif())
        elif ext == ".webp":
            chunks, trailing = parse_webp(data)
            bad_chunks = [c.fourcc.decode("latin-1", "replace") for c in chunks if c.fourcc not in WEBP_KEEP_CHUNKS]
            if bad_chunks:
                issues.append("Metadata WebP chunk(s) remain: " + ", ".join(sorted(set(bad_chunks))))
            if trailing:
                issues.append(f"{len(trailing)} trailing byte(s) after RIFF payload remain")
            for chunk in chunks:
                if chunk.fourcc == b"VP8X" and chunk.payload and (chunk.payload[0] & WEBP_METADATA_FLAGS):
                    issues.append("VP8X header still advertises metadata chunks")
            checks["metadata_chunks_removed"] = not bad_chunks
            checks["vp8x_flags_cleared"] = not any(
                c.fourcc == b"VP8X" and c.payload and (c.payload[0] & WEBP_METADATA_FLAGS) for c in chunks
            )
            with Image.open(path) as im:
                im.load()
                if len(im.getexif()):
                    issues.append("EXIF tags are still readable")
                checks["exif_absent"] = not len(im.getexif())
        else:
            with Image.open(path) as im:
                im.load()
                info = im.info
                for key, label in (
                    ("exif", "EXIF"),
                    ("xmp", "XMP"),
                    ("XML:com.adobe.xmp", "XMP"),
                    ("icc_profile", "ICC profile"),
                    ("comment", "Comment"),
                    ("photoshop", "IPTC/Photoshop metadata"),
                ):
                    if info.get(key):
                        issues.append(f"{label} is still present")
                if ext not in (".tif", ".tiff"):
                    # Pillow exposes TIFF's structural tags through getexif(), so
                    # TIFF is audited via tag_v2 and info instead.
                    try:
                        if len(im.getexif()):
                            issues.append("EXIF tags are still readable")
                    except Exception:
                        pass
                tags = getattr(im, "tag_v2", None)
                if tags is not None:
                    for tag, label in TIFF_FORBIDDEN_TAGS.items():
                        if tag in tags:
                            issues.append(f"TIFF tag '{label}' remains")
                checks["metadata_removed"] = not issues
        if ext in (".tif", ".tiff"):
            try:
                import tifffile

                forbidden_names = {
                    "MakerNote", "MakerNotes", "ExifTag", "GPSInfo", "XMP", "IPTC",
                    "Photoshop", "Software", "Artist", "Copyright", "ImageDescription", "HostComputer",
                }
                with tifffile.TiffFile(path) as tif:
                    for page in _iter_tiff_pages(tif.pages):
                        for tag in page.tags.values():
                            if tag.code in TIFF_FORBIDDEN_TAGS or tag.name in forbidden_names:
                                label = TIFF_FORBIDDEN_TAGS.get(tag.code, tag.name)
                                issues.append(f"TIFF tag '{label}' remains")
            except ImportError:
                pass
            except Exception as exc:
                issues.append(f"Could not structurally audit TIFF: {exc}")
        elif ext == ".bmp":
            try:
                raw = _read_limited(path)
                declared = int.from_bytes(raw[2:6], "little") if len(raw) >= 6 else 0
                if 0 < declared < len(raw):
                    issues.append("BMP trailing bytes remain")
            except ImageCleanError:
                raise
            except OSError:
                pass
        elif ext == ".gif":
            try:
                raw = _read_limited(path)
                trailer = _gif_trailer_end(raw)
                if trailer is None or trailer != len(raw):
                    issues.append("GIF trailing bytes remain or GIF structure is malformed")
            except ImageCleanError:
                raise
            except OSError:
                pass
        elif ext in (".avif", ".heic", ".heif"):
            if _has_trailing_data(path):
                issues.append("Trailing bytes after image remain")
        xattr_audit = filesystem_metadata_audit(path)
        checks["xattrs_clean"] = {
            "clean": True,
            "present": False,
            "error": "inconclusive",
        }.get(xattr_audit.status, "inconclusive")
        issues.extend(xattr_audit.issues)
    except Exception as exc:
        issues.append(f"Could not verify file: {exc}")

    report = VerificationReport(verified=not issues, issues=issues, checks=checks, stream_check="not_applicable")
    return report


# ---------------------------------------------------------------------------
# Public cleaning entry point
# ---------------------------------------------------------------------------


def _make_temp_in(workdir: Path, suffix: str) -> Path:
    """Create an empty 0600 output file inside a private work directory."""
    tmp_path = workdir / f"output{suffix}"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    return tmp_path


def clean_image(
    source: str | Path,
    output_dir: str | Path | None = None,
    *,
    cancel_event: threading.Event | None = None,
) -> ProcessResult:
    """Create a metadata-free copy of an image, verify it, then publish it."""
    source = Path(source)
    result = ProcessResult(source=source, kind=MediaKind.IMAGE, action=Action.CLEAN, success=False)
    if not source.is_file():
        result.error = "Source file does not exist."
        return result
    if cancel_event is not None and cancel_event.is_set():
        result.canceled = True
        result.error = "Cancelled."
        return result
    try:
        _check_input_size(source)
    except (OSError, ImageCleanError) as exc:
        result.error = str(exc) or exc.__class__.__name__
        return result

    dest_dir = Path(output_dir) if output_dir is not None else source.parent
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        result.error = f"Could not create output folder: {exc}"
        return result
    ext = source.suffix.lower()
    is_raw = ext in RAW_EXTENSIONS
    out_ext = ".jpg" if is_raw else ext
    fmt = _format_for_extension(out_ext)
    if not fmt:
        result.error = f"Unsupported image extension: {source.suffix or '(none)'}"
        return result
    if fmt == "HEIF" and not HEIF_AVAILABLE:
        result.error = "HEIC/HEIF support requires the 'pillow-heif' package."
        return result

    note = ""
    if is_raw:
        note = " RAW/DNG data was decoded and saved as a clean JPEG (raw sensor data is not preserved)."
    elif fmt in ("AVIF", "HEIF"):
        try:
            with Image.open(source) as probe_image:
                if getattr(probe_image, "n_frames", 1) > 1:
                    note = " Multi-frame sequence was reduced to its first frame."
        except Exception:
            pass

    try:
        workdir = create_private_workdir(dest_dir)
    except OSError as exc:
        result.error = f"Could not create temporary work folder: {exc}"
        return result
    try:
        tmp_path = _make_temp_in(workdir, out_ext)
    except OSError as exc:
        shutil.rmtree(workdir, ignore_errors=True)
        result.error = f"Could not create temporary file: {exc}"
        return result

    dest: Path | None = None
    try:
        if is_raw:
            removed = _raw_metadata_names(source)
            _clean_raw_to_jpeg(source, tmp_path)
            method = "raw-reencoded"
        elif ext in JPEG_EXTENSIONS:
            removed, method = _clean_jpeg(source, tmp_path)
        elif ext == ".png":
            removed, method = _clean_png(source, tmp_path)
        elif ext == ".webp":
            removed, method = _clean_webp(source, tmp_path)
        else:
            removed = _pillow_metadata_names(source)
            _pillow_clean_to(source, tmp_path, fmt, force_rgba=(fmt == "GIF"))
            method = "reencoded"
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Cancelled.")
        if not tmp_path.is_file() or tmp_path.stat().st_size == 0:
            raise ImageCleanError("Cleaning produced no output.")
        if tmp_path.stat().st_size > MAX_IMAGE_OUTPUT_BYTES:
            raise ImageCleanError(
                f"Cleaned image is too large (limit: {MAX_IMAGE_OUTPUT_BYTES // (1024 * 1024)} MB output)."
            )
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        expected_stat = os.lstat(tmp_path)
        # Verify the temporary file BEFORE it is published under its final name.
        report = verify_image(tmp_path)
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Cancelled.")
        if not report.verified:
            result.error = report.as_text()
            result.verification = report
            return result
        dest = publish_output(
            tmp_path,
            dest_dir,
            source.stem,
            "_clean",
            out_ext,
            expected_stat=expected_stat,
        )
    except InterruptedError:
        result.canceled = True
        result.error = "Cancelled."
        return result
    except (ImageCleanError, OSError, ValueError) as exc:
        result.error = str(exc) or exc.__class__.__name__
        return result
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    result.success = True
    result.output = dest
    result.method = method
    result.removed = removed
    result.verification = report
    if removed:
        result.message = f"Removed {', '.join(removed)}."
    else:
        result.message = "No embedded metadata found; file rewritten clean."
    if method == "reencoded" and not is_raw and not note:
        if ext in JPEG_EXTENSIONS:
            note = " Re-encoded via Pillow (lossy JPEG fallback) because jpegtran was unavailable or the image was not MCU-aligned."
        else:
            note = " Re-encoded cleanly; original compression is not preserved."
    result.message += note
    return result
