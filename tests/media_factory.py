"""Test helpers that build real media fixtures with FFmpeg and Pillow."""

from __future__ import annotations

import json
import os
import struct
import subprocess
from pathlib import Path

from PIL import Image, ImageDraw, PngImagePlugin

ROOT = Path(__file__).resolve().parents[1]
DEMO_MOV = (
    Path(os.environ["TRACEWIPER_DEMO_MOV"]).expanduser()
    if os.environ.get("TRACEWIPER_DEMO_MOV")
    else None
)
STATIC_FFMPEG = ROOT / "vendor" / "ffmpeg" / "bin" / "ffmpeg"
STATIC_FFPROBE = ROOT / "vendor" / "ffmpeg" / "bin" / "ffprobe"

CANARY_STRINGS = [
    b"Canary",
    b"TRAILING-CANARY",
    b"SelfTestCanary",
]

META_ARGS = [
    "-metadata",
    "title=CanaryTitle",
    "-metadata",
    "artist=CanaryArtist",
    "-metadata",
    "comment=CanaryComment",
    "-metadata",
    "location=+12.3456-045.6789/",
    "-metadata",
    "make=CanaryMake",
    "-metadata",
    "model=CanaryModel",
    "-metadata",
    "creation_time=2024-01-02T03:04:05Z",
    "-metadata:s:v:0",
    "handler_name=CanaryHandler",
]


def run(cmd: list[str], *, check: bool = True, timeout: float = 180) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        [str(c) for c in cmd],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        timeout=timeout,
    )
    if check and proc.returncode != 0:
        raise AssertionError(
            f"Command failed ({proc.returncode}): {' '.join(str(c) for c in cmd)}\n{proc.stderr[-2000:]}"
        )
    return proc


def ffmpeg(*args, check: bool = True, timeout: float = 180) -> subprocess.CompletedProcess:
    return run(["ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error", *args], check=check, timeout=timeout)


def ffprobe(path: str | Path) -> dict:
    proc = run(
        [
            "ffprobe",
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            "-show_chapters",
            str(path),
        ]
    )
    return json.loads(proc.stdout or "{}")


def base_image(width: int = 160, height: int = 120) -> Image.Image:
    image = Image.new("RGB", (width, height))
    pixels = image.load()
    for y in range(height):
        for x in range(width):
            pixels[x, y] = ((x * 2) % 256, (y * 3) % 256, ((x + y) * 2) % 256)
    ImageDraw.Draw(image).rectangle((8, 8, min(40, width - 1), min(28, height - 1)), fill=(255, 0, 0))
    return image


def make_exif(orientation: int = 1, gps: bool = True) -> Image.Exif:
    exif = Image.Exif()
    exif[0x010F] = "CanaryMake"
    exif[0x0110] = "CanaryModel"
    exif[0x0131] = "CanarySoftware"
    exif[0x0132] = "2024:01:02 03:04:05"
    exif[0x010E] = "CanaryDescription"
    exif[0x0112] = orientation
    if gps:
        exif[0x8825] = {
            1: "N",
            2: (12.0, 34.0, 56.0),
            3: "E",
            4: (45.0, 6.0, 7.0),
        }
    return exif


def exif_bytes(orientation: int = 1, gps: bool = True) -> bytes:
    return make_exif(orientation, gps).tobytes()


def canaries_present(data: bytes, include: list[bytes] | None = None) -> list[bytes]:
    needles = CANARY_STRINGS + [b"CanaryMake", b"CanaryModel", b"CanarySoftware", b"CanaryComment"]
    if include:
        needles += include
    return [needle for needle in dict.fromkeys(needles) if needle in data]


# ---------------------------------------------------------------------------
# Image fixtures
# ---------------------------------------------------------------------------


def save_jpeg(path: Path, *, orientation: int = 1, size: tuple[int, int] = (160, 120), trailing: bool = True) -> Path:
    image = base_image(*size)
    image.save(
        path,
        format="JPEG",
        quality=92,
        exif=exif_bytes(orientation),
        icc_profile=b"CanaryICC" * 20,
        comment=b"CanaryComment",
    )
    if trailing:
        with open(path, "ab") as handle:
            handle.write(b"TRAILING-CANARY-JPEG")
    return path


def save_png(path: Path, *, trailing: bool = True) -> Path:
    image = base_image()
    info = PngImagePlugin.PngInfo()
    info.add_text("Author", "CanaryAuthor")
    info.add_itxt("Comment", "CanaryPNGComment")
    info.add_text("Description", "CanaryPNGDesc", zip=True)
    info.add(b"tIME", struct.pack(">HBBBBB", 2024, 1, 2, 3, 4, 5))
    image.save(
        path,
        format="PNG",
        pnginfo=info,
        exif=exif_bytes(1),
        icc_profile=b"CanaryICC" * 20,
    )
    if trailing:
        with open(path, "ab") as handle:
            handle.write(b"TRAILING-CANARY-PNG")
    return path


def save_apng(path: Path) -> Path:
    frame1 = Image.new("RGB", (48, 48), (255, 0, 0))
    frame2 = Image.new("RGB", (48, 48), (0, 0, 255))
    info = PngImagePlugin.PngInfo()
    info.add_text("Author", "CanaryAPNGAuthor")
    frame1.save(path, format="PNG", save_all=True, append_images=[frame2], duration=100, loop=0, pnginfo=info)
    with open(path, "ab") as handle:
        handle.write(b"TRAILING-CANARY-APNG")
    return path


def save_webp(path: Path, *, orientation: int = 1, animated: bool = False, trailing: bool = True) -> Path:
    image = base_image()
    kwargs = dict(
        format="WEBP",
        lossless=True,
        exif=exif_bytes(orientation),
        xmp=b"<xmp>CanaryXMP</xmp>",
        icc_profile=b"CanaryICC" * 20,
    )
    if animated:
        frame2 = Image.new("RGB", image.size, (0, 0, 255))
        image.save(path, save_all=True, append_images=[frame2], duration=100, loop=0, **kwargs)
    else:
        image.save(path, **kwargs)
    if trailing:
        with open(path, "ab") as handle:
            handle.write(b"TRAILING-CANARY-WEBP")
    return path


def save_tiff(path: Path, *, pages: int = 1) -> Path:
    image = base_image()
    kwargs = dict(
        format="TIFF",
        exif=exif_bytes(1),
        tiffinfo={270: "CanaryTIFFDescription", 305: "CanaryTIFFSoftware", 315: "CanaryArtist"},
        icc_profile=b"CanaryICC" * 20,
    )
    if pages > 1:
        second = Image.new("RGB", image.size, (10, 20, 30))
        image.save(path, save_all=True, append_images=[second], **kwargs)
    else:
        image.save(path, **kwargs)
    return path


def save_bmp(path: Path, *, trailing: bool = True) -> Path:
    base_image().save(path, format="BMP")
    if trailing:
        with open(path, "ab") as handle:
            handle.write(b"TRAILING-CANARY-BMP")
    return path


def save_gif(path: Path, *, animated: bool = True) -> Path:
    frame1 = base_image()
    kwargs = dict(format="GIF", comment=b"CanaryGIFComment")
    if animated:
        frame2 = Image.new("RGB", frame1.size, (10, 20, 30))
        frame1.save(path, save_all=True, append_images=[frame2], duration=100, loop=0, **kwargs)
    else:
        frame1.save(path, **kwargs)
    return path


def save_avif(path: Path) -> Path:
    base_image().save(path, format="AVIF", quality=80, exif=exif_bytes(1))
    return path


def save_heic(path: Path) -> Path:
    from pillow_heif import register_heif_opener

    register_heif_opener()
    base_image().save(path, format="HEIF", quality=80, exif=exif_bytes(1))
    return path


# ---------------------------------------------------------------------------
# Video fixtures
# ---------------------------------------------------------------------------


def _video_codec_args(codec: str) -> list[str]:
    if codec == "h264":
        return ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-flags:v", "+bitexact"]
    if codec == "hevc":
        return [
            "-c:v",
            "libx265",
            "-preset",
            "ultrafast",
            "-x265-params",
            "log-level=error",
            "-pix_fmt",
            "yuv420p",
            "-tag:v",
            "hvc1",
            "-flags:v",
            "+bitexact",
        ]
    if codec == "vp9":
        return [
            "-c:v",
            "libvpx-vp9",
            "-b:v",
            "200k",
            "-deadline",
            "realtime",
            "-cpu-used",
            "8",
            "-flags:v",
            "+bitexact",
        ]
    if codec == "vp8":
        return [
            "-c:v",
            "libvpx",
            "-b:v",
            "200k",
            "-deadline",
            "realtime",
            "-cpu-used",
            "8",
            "-flags:v",
            "+bitexact",
        ]
    if codec == "mpeg4":
        return ["-c:v", "mpeg4", "-q:v", "5", "-flags:v", "+bitexact"]
    if codec == "theora":
        return ["-c:v", "libtheora", "-q:v", "5"]
    if codec == "wmv2":
        return ["-c:v", "wmv2", "-q:v", "5", "-flags:v", "+bitexact"]
    if codec == "prores":
        return ["-c:v", "prores_ks", "-profile:v", "0", "-pix_fmt", "yuv422p10le"]
    raise ValueError(f"Unknown test video codec: {codec}")


def _audio_codec_args(codec: str) -> list[str]:
    if codec == "aac":
        return ["-c:a", "aac", "-b:a", "96k", "-flags:a", "+bitexact"]
    if codec == "ac3":
        return ["-c:a", "ac3", "-b:a", "96k", "-flags:a", "+bitexact"]
    if codec == "mp3":
        return ["-c:a", "libmp3lame", "-b:a", "96k", "-flags:a", "+bitexact"]
    if codec == "opus":
        return ["-c:a", "libopus", "-b:a", "64k", "-flags:a", "+bitexact"]
    if codec == "vorbis":
        return ["-c:a", "libvorbis", "-q:a", "3"]
    if codec == "wmav2":
        return ["-c:a", "wmav2", "-b:a", "96k", "-flags:a", "+bitexact"]
    if codec == "pcm_s16le":
        return ["-c:a", "pcm_s16le"]
    raise ValueError(f"Unknown test audio codec: {codec}")


def make_video(
    path: Path,
    *,
    vcodec: str = "h264",
    acodec: str = "aac",
    metadata: bool = True,
    duration: float = 1.0,
    size: str = "160x120",
    fps: int = 24,
    no_audio: bool = False,
    extra_v: list[str] | None = None,
    extra_out: list[str] | None = None,
) -> Path:
    args: list[str] = [
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=size={size}:rate={fps}:duration={duration}",
    ]
    if not no_audio:
        args += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}"]
    args += _video_codec_args(vcodec)
    if extra_v:
        args += extra_v
    if no_audio:
        args += ["-an"]
    else:
        args += _audio_codec_args(acodec)
    args += ["-fflags", "+bitexact"]
    if metadata:
        args += META_ARGS
    if extra_out:
        args += extra_out
    args += [str(path)]
    ffmpeg(*args)
    return path


def make_full_mp4(path: Path) -> Path:
    """MP4 with H.264/AAC, GPS/camera/title tags, 2 chapters, cover art and a data track."""
    base = path.with_name(path.stem + "_base.mp4")
    with_chapters = path.with_name(path.stem + "_chap.mp4")
    chapters_file = path.with_name(path.stem + "_chapters.txt")
    chapters_file.write_text(
        ";FFMETADATA1\n"
        "[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=500\ntitle=CanaryChapterOne\n"
        "[CHAPTER]\nTIMEBASE=1/1000\nSTART=500\nEND=1000\ntitle=CanaryChapterTwo\n",
        encoding="utf-8",
    )
    make_video(base, vcodec="h264", acodec="aac", metadata=True)
    ffmpeg(
        "-i",
        base,
        "-i",
        chapters_file,
        "-map",
        "0:v",
        "-map",
        "0:a",
        "-map_chapters",
        "1",
        "-c",
        "copy",
        with_chapters,
    )
    ffmpeg(
        "-i",
        with_chapters,
        "-f",
        "lavfi",
        "-i",
        "color=c=red:size=64x64:duration=0.04",
        "-map",
        "0:v:0",
        "-map",
        "0:a:0",
        "-map",
        "1:v:0",
        "-map_chapters",
        "0",
        "-c:v:0",
        "copy",
        "-c:a",
        "copy",
        "-c:v:1",
        "mjpeg",
        "-disposition:v:1",
        "attached_pic",
        *META_ARGS,
        path,
    )
    for intermediate in (base, with_chapters, chapters_file):
        intermediate.unlink(missing_ok=True)
    return path


def frame_hashes(path: str | Path, stream: str = "v:0") -> list[str]:
    """Decoded frame checksums via framemd5 (hash column only)."""
    proc = run(
        [
            "ffmpeg",
            "-hide_banner",
            "-nostdin",
            "-v",
            "error",
            "-i",
            str(path),
            "-map",
            f"0:{stream}",
            "-f",
            "framemd5",
            "-",
        ]
    )
    hashes: list[str] = []
    for line in proc.stdout.splitlines():
        if not line or line.startswith("#"):
            continue
        parts = [part.strip() for part in line.split(",")]
        if len(parts) >= 6:
            hashes.append(parts[-1])
    return hashes


def decode_ok(path: str | Path) -> bool:
    proc = ffmpeg("-v", "error", "-i", str(path), "-f", "null", "-", check=False)
    return proc.returncode == 0


def primary_video_stream(probe: dict) -> dict:
    for stream in probe.get("streams", []):
        if stream.get("codec_type") == "video" and not stream.get("disposition", {}).get("attached_pic"):
            return stream
    raise AssertionError("No primary video stream in probe")


def rotation_of(stream: dict) -> int | None:
    for side_data in stream.get("side_data_list", []) or []:
        if "rotation" in side_data:
            return int(side_data["rotation"])
    return None


def temp_leftovers(directory: Path) -> list[Path]:
    return [p for p in directory.iterdir() if p.name.startswith(".tracewiper-")]


# ---------------------------------------------------------------------------
# Metadata-inspector fixtures
# ---------------------------------------------------------------------------


def add_jpeg_xmp(path: Path, xmp: bytes) -> Path:
    """Insert an APP1 XMP segment immediately after the JPEG SOI marker."""
    data = path.read_bytes()
    if not data.startswith(b"\xff\xd8"):
        raise AssertionError("JPEG fixture is missing SOI")
    payload = b"http://ns.adobe.com/xap/1.0/\x00" + xmp
    if len(payload) + 2 > 0xFFFF:
        raise AssertionError("XMP fixture is too large for one JPEG APP1 segment")
    segment = b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload
    path.write_bytes(data[:2] + segment + data[2:])
    return path


def camera_exif_with_thumbnail(orientation: int = 1) -> bytes:
    """Build camera-style TIFF EXIF (ExifIFD/GPS/IFD1 thumbnail), little endian."""
    import io as _io

    thumb_buf = _io.BytesIO()
    base_image(32, 24).save(thumb_buf, format="JPEG", quality=80)
    thumbnail = thumb_buf.getvalue()

    def ascii_val(text: str) -> tuple[int, int, bytes]:
        raw = text.encode("ascii") + b"\x00"
        return 2, len(raw), raw

    def undef_val(raw: bytes) -> tuple[int, int, bytes]:
        return 7, len(raw), raw

    def short_val(value: int) -> tuple[int, int, bytes]:
        return 3, 1, struct.pack("<H", value)

    def byte_val(value: int) -> tuple[int, int, bytes]:
        return 1, 1, bytes([value])

    def rational_val(*pairs: tuple[int, int]) -> tuple[int, int, bytes]:
        return 5, len(pairs), b"".join(struct.pack("<II", n, d) for n, d in pairs)

    ifd0_entries = [
        (0x010F, *ascii_val("CamMake")),
        (0x0110, *ascii_val("CamModel")),
        (0x0112, *short_val(orientation)),
        (0x0131, *ascii_val("CamSoftware")),
        (0x013B, *ascii_val("CamArtist")),
        (0x8298, *ascii_val("CamCopyright")),
        (0x8769, 4, 1, b"EXIF_PTR"),  # patched after offsets are known
        (0x8825, 4, 1, b"GPS_PTR"),
    ]
    exif_entries = [
        (0x9003, *ascii_val("2024:05:06 07:08:09")),
        (0x927C, *undef_val(b"MAKERNOTE-CANARY-BYTES")),
        (0x9286, *undef_val(b"ASCII\x00\x00\x00CamUserComment")),
        (0xA430, *ascii_val("CamOwner")),
        (0xA431, *ascii_val("CamSerial")),
        (0xA434, *ascii_val("CamLens")),
        (0xA435, *ascii_val("CamLensSerial")),
    ]
    gps_entries = [
        (1, *ascii_val("N")),
        (2, *rational_val((12, 1), (34, 1), (56, 1))),
        (3, *ascii_val("E")),
        (4, *rational_val((45, 1), (6, 1), (7, 1))),
        (5, *byte_val(0)),
        (6, *rational_val((1234, 10))),
        (27, *undef_val(b"ASCII\x00\x00\x00GPS")),
    ]
    ifd1_entries = [
        (0x0103, *short_val(6)),
        (0x0201, 4, 1, b"THUMB_OFF"),
        (0x0202, 4, 1, struct.pack("<I", len(thumbnail))),
    ]
    ifds = [ifd0_entries, exif_entries, gps_entries, ifd1_entries]
    ifd_offsets = []
    cursor = 8
    for entries in ifds:
        ifd_offsets.append(cursor)
        cursor += 2 + 12 * len(entries) + 4
    data_start = cursor
    external_size = 0
    for entries in ifds:
        for _tag, _typ, _count, data in entries:
            if data in (b"EXIF_PTR", b"GPS_PTR", b"THUMB_OFF"):
                continue
            if len(data) > 4:
                external_size += len(data)
                if len(data) & 1:
                    external_size += 1
    thumbnail_offset = data_start + external_size
    pointers = {
        b"EXIF_PTR": ifd_offsets[1],
        b"GPS_PTR": ifd_offsets[2],
        b"THUMB_OFF": thumbnail_offset,
    }
    data_area = bytearray()
    ifd_bytes = []
    for ifd_index, entries in enumerate(ifds):
        entries = sorted(entries, key=lambda item: item[0])
        table = bytearray(struct.pack("<H", len(entries)))
        for tag, typ, count, data in entries:
            if data in pointers:
                raw4 = struct.pack("<I", pointers[data])
            elif len(data) <= 4:
                raw4 = data + b"\x00" * (4 - len(data))
            else:
                offset = data_start + len(data_area)
                raw4 = struct.pack("<I", offset)
                data_area += data
                if len(data) & 1:
                    data_area += b"\x00"
            table += struct.pack("<HHI", tag, typ, count) + raw4
        next_ifd = ifd_offsets[3] if ifd_index == 0 else 0
        table += struct.pack("<I", next_ifd)
        ifd_bytes.append(bytes(table))
    tiff = bytearray(b"II*\x00" + struct.pack("<I", 8))
    tiff += b"".join(ifd_bytes)
    tiff += data_area
    tiff += thumbnail
    return bytes(tiff)


def save_camera_jpeg(path: Path, *, orientation: int = 1) -> Path:
    base_image(132, 96).save(
        path,
        format="JPEG",
        quality=92,
        exif=b"Exif\x00\x00" + camera_exif_with_thumbnail(orientation),
        comment=b"CamComment",
    )
    return path
