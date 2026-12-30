"""Metadata inspector and before/after diff tests."""

from __future__ import annotations

import struct
import subprocess
import sys
import threading
import time
import zlib
from pathlib import Path

import pytest

from media_factory import (
    add_jpeg_xmp,
    base_image,
    make_full_mp4,
    make_video,
    save_apng,
    save_avif,
    save_bmp,
    save_camera_jpeg,
    save_gif,
    save_heic,
    save_jpeg,
    save_png,
    save_tiff,
    save_webp,
)
from tracewiper.core import (
    clean_image,
    clean_video,
    compare_metadata,
    inspect_metadata,
)
from tracewiper.core.inspection import _parse_xmp_coord


def _field(report, key: str):
    return report.get(key)


def test_jpeg_inspector_reports_fields_gps_and_removed_diff(tmp_path: Path) -> None:
    source = save_jpeg(tmp_path / "photo.jpg")
    report = inspect_metadata(source)
    assert report.error is None
    assert report.kind is not None and report.kind.value == "image"
    values = {field.label: field.value for field in report.fields}
    assert values["Camera make"] == "CanaryMake"
    assert values["Camera model"] == "CanaryModel"
    assert values["Software"] == "CanarySoftware"
    assert values["File change date/time"] == "2024:01:02 03:04:05"
    assert values["Image description"] == "CanaryDescription"
    assert values["Comment"] == "CanaryComment"
    assert any(field.label == "ICC color profile" for field in report.fields)
    assert any(field.label == "Trailing data after image" for field in report.fields)
    assert len(report.gps) == 1
    gps = report.gps[0]
    assert gps.latitude == pytest.approx(12.582222, abs=1e-5)
    assert gps.longitude == pytest.approx(45.101944, abs=1e-5)
    assert gps.source == "EXIF GPS"

    result = clean_image(source, tmp_path / "out")
    assert result.success, result.error
    comparison = compare_metadata(source, result.output)
    assert comparison.error is None
    assert comparison.after_error is None
    assert comparison.before_count > 0
    assert comparison.after_count == 0
    assert comparison.removed_count == comparison.before_count
    assert comparison.remaining_count == 0
    assert all(row.status == "Removed" for row in comparison.rows)
    assert all(row.after is None for row in comparison.rows)
    text = comparison.as_text()
    assert "TraceWiper metadata report" in text
    assert "Removed:" in text
    assert "GPS: 12.582222, 45.101944" in text


def test_camera_style_exif_thumbnail_owner_serial_lens_and_xmp(tmp_path: Path) -> None:
    source = save_camera_jpeg(tmp_path / "camera.jpg")
    add_jpeg_xmp(
        source,
        b'<x:xmpmeta xmlns:x="adobe:ns:meta/">'
        b'<rdf:RDF><rdf:Description xmp:CreatorTool="CanaryXMPTool" '
        b'dc:creator="CanaryXMPAuthor" photoshop:City="CanaryCity" '
        b'exif:GPSLatitude="12,34.5N" exif:GPSLongitude="45,6.5E"/>'
        b"</rdf:RDF></x:xmpmeta>",
    )
    report = inspect_metadata(source)
    assert report.error is None
    fields = {field.key: field for field in report.fields}
    assert fields["exif:CameraOwnerName"].value == "CamOwner"
    assert fields["exif:BodySerialNumber"].value == "CamSerial"
    assert fields["exif:LensModel"].value == "CamLens"
    assert fields["exif:LensSerialNumber"].value == "CamLensSerial"
    assert fields["exif:DateTimeOriginal"].value == "2024:05:06 07:08:09"
    assert fields["exif:UserComment"].value == "CamUserComment"
    assert fields["exif:MakerNote"].category == "Camera & device"
    assert "22 bytes" in fields["exif:MakerNote"].value
    assert fields["exif:Thumbnail"].category == "Embedded thumbnail"
    assert "JPEG" in fields["exif:Thumbnail"].value
    assert "32×24" in fields["exif:Thumbnail"].value
    assert fields["xmp:dc:creator"].value == "CanaryXMPAuthor"
    assert fields["xmp:xmp:creatortool"].value == "CanaryXMPTool"
    assert fields["xmp:photoshop:city"].value == "CanaryCity"
    assert fields["xmp:exif:gpslatitude"].value == "12,34.5N"
    assert {point.source for point in report.gps} == {"EXIF GPS", "XMP GPS"}

    result = clean_image(source, tmp_path / "out")
    assert result.success, result.error
    comparison = compare_metadata(source, result.output)
    assert comparison.error is None
    assert comparison.removed_count == comparison.before_count
    assert comparison.remaining_count == 0
    assert comparison.after_count == 0


@pytest.mark.parametrize(
    ("filename", "maker", "expected"),
    [
        ("image.png", save_png, ("PNG text: Author", "CanaryAuthor")),
        ("image.webp", save_webp, ("XMP block (WebP)", None)),
        ("image.tif", save_tiff, ("Artist / author", "CanaryArtist")),
        ("image.gif", save_gif, ("Comment", "CanaryGIFComment")),
        ("image.bmp", save_bmp, ("Trailing data after image", None)),
        ("anim.png", save_apng, ("PNG text: Author", "CanaryAPNGAuthor")),
        ("image.avif", save_avif, ("Camera make", "CanaryMake")),
        ("image.heic", save_heic, ("Camera make", "CanaryMake")),
    ],
)
def test_supported_image_formats_inspect_and_clean_diff(tmp_path: Path, filename: str, maker, expected) -> None:
    source = maker(tmp_path / filename)
    report = inspect_metadata(source)
    assert report.error is None
    assert report.fields
    labels = {field.label: field.value for field in report.fields}
    expected_label, expected_value = expected
    assert any(
        field.label == expected_label and (expected_value is None or field.value == expected_value)
        for field in report.fields
    )
    assert filename in {"image.png", "anim.png", "image.tif", "image.gif", "image.bmp"} or len(report.gps) >= 1

    result = clean_image(source, tmp_path / "out")
    assert result.success, result.error
    comparison = compare_metadata(source, result.output)
    assert comparison.error is None, comparison.error
    assert comparison.before_count == len(report.fields)
    assert comparison.after_count == 0
    assert comparison.remaining_count == 0
    assert comparison.removed_count == comparison.before_count


def test_video_inspector_fields_gps_thumbnail_chapters_and_diff(tmp_path: Path) -> None:
    source = make_full_mp4(tmp_path / "full.mp4")
    report = inspect_metadata(source)
    assert report.error is None
    assert report.kind is not None and report.kind.value == "video"
    labels = {field.label: field.value for field in report.fields}
    assert labels["Location"] == "+12.3456-045.6789/"
    assert labels["Title"] == "CanaryTitle"
    assert labels["Artist"] == "CanaryArtist"
    assert labels["Comment"] == "CanaryComment"
    assert labels["Creation time"].startswith("2024-01-02T03:04:05")
    assert "Embedded cover art" in labels
    assert "mjpeg 64×64" in labels["Embedded cover art"]
    assert labels["Chapters"] == "2 chapter(s)"
    assert labels["Chapter 1: Title"] == "CanaryChapterOne"
    assert "Data/timecode tracks" in labels["Extra tracks"]
    assert any(label.startswith("MP4 metadata box:") for label in labels)
    assert len(report.gps) == 1
    assert report.gps[0].latitude == pytest.approx(12.3456)
    assert report.gps[0].longitude == pytest.approx(-45.6789)

    result = clean_video(source, tmp_path / "out", deep_clean=True)
    assert result.success, result.error
    comparison = compare_metadata(source, result.output)
    assert comparison.error is None
    assert comparison.before_count > 0
    assert comparison.after_count == 0
    assert comparison.removed_count == comparison.before_count
    assert comparison.remaining_count == 0


def test_video_mov_gps_and_camera_tags_inspected(tmp_path: Path) -> None:
    source = make_video(tmp_path / "clip.mov", vcodec="h264", acodec="aac", metadata=True)
    report = inspect_metadata(source)
    assert report.error is None
    values = {field.label: field.value for field in report.fields}
    assert values["Location"] == "+12.3456-045.6789/"
    assert values["Camera make"] == "CanaryMake"
    assert values["Camera model"] == "CanaryModel"
    assert values["Title"] == "CanaryTitle"
    assert report.gps and report.gps[0].latitude == pytest.approx(12.3456)


def test_inspector_refuses_symlink_missing_unsupported_and_cancelled(tmp_path: Path) -> None:
    real = save_png(tmp_path / "real.png")
    link = tmp_path / "link.png"
    link.symlink_to(real)
    report = inspect_metadata(link)
    assert report.error and "symlinks are not followed" in report.error.lower()

    missing = inspect_metadata(tmp_path / "missing.png")
    assert missing.error and "Could not inspect file" in missing.error

    text = tmp_path / "notes.txt"
    text.write_text("hello", encoding="utf-8")
    unsupported = inspect_metadata(text)
    assert unsupported.error == "Unsupported file type."

    cancel = threading.Event()
    cancel.set()
    cancelled = inspect_metadata(real, cancel_event=cancel)
    assert cancelled.error == "Cancelled."


def test_inspector_enforces_image_size_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tracewiper.core import inspection

    source = save_png(tmp_path / "image.png")
    monkeypatch.setattr(inspection, "MAX_IMAGE_INPUT_BYTES", 32)
    report = inspect_metadata(source)
    assert report.error and "too large" in report.error.lower()


def test_malformed_and_cyclic_exif_are_bounded_and_reported(tmp_path: Path) -> None:
    source = tmp_path / "bad-exif.jpg"
    base_image(64, 48).save(source, format="JPEG", quality=90)
    data = source.read_bytes()
    # APP1 Exif with a TIFF header whose IFD0 entry count is huge and offsets
    # are out of bounds.
    bad_exif = b"Exif\x00\x00II*\x00" + struct.pack("<I", 8) + b"\xff\xff" + b"\x00" * 20
    payload = bad_exif
    segment = b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload
    source.write_bytes(data[:2] + segment + data[2:])
    report = inspect_metadata(source)
    assert report.error is None
    assert any("unparseable" in field.label.lower() or "parse" in field.key for field in report.fields)

    # Self-referential ExifIFD pointer must not loop forever.
    tiff = bytearray(b"II*\x00" + struct.pack("<I", 8))
    tiff += struct.pack("<H", 1)
    tiff += struct.pack("<HHI", 0x8769, 4, 1) + struct.pack("<I", 8)
    tiff += struct.pack("<I", 0)
    cyclic = tmp_path / "cyclic.jpg"
    cyclic.write_bytes(data[:2] + b"\xff\xe1" + struct.pack(">H", len(tiff) + 8) + b"Exif\x00\x00" + bytes(tiff) + data[2:])
    report = inspect_metadata(cyclic)
    assert report.error is None
    assert any(
        any(token in (field.key + " " + field.label + " " + field.value).lower() for token in ("parse", "unparseable", "malformed", "cycle"))
        for field in report.fields
    )


def test_metadata_values_are_sanitized_and_truncated(tmp_path: Path) -> None:
    source = tmp_path / "long.jpg"
    long_comment = b"Line1\nLine2\x00\x07" + b"<b>script</b>" * 200
    base_image(64, 48).save(source, format="JPEG", quality=90, comment=long_comment)
    report = inspect_metadata(source)
    assert report.error is None
    comments = [field for field in report.fields if field.label == "Comment"]
    assert len(comments) == 1
    value = comments[0].value
    assert len(value) <= 300
    assert value.endswith("…")
    assert "\x00" not in value and "\n" not in value and "\x07" not in value
    assert "<b>script</b>" in value  # kept as literal plain text, not interpreted


def test_large_xmp_is_bounded_and_entities_are_plain_text(tmp_path: Path) -> None:
    xmp = (
        b'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF>'
        b'<rdf:Description xmp:CreatorTool="Canary &amp; Tool" '
        b'dc:creator="CanaryAuthor"/>'
        + (b"<!-- padding -->" * 30000)
        + b"</rdf:RDF></x:xmpmeta>"
    )
    assert len(xmp) > 256 * 1024
    source = tmp_path / "big-xmp.webp"
    base_image(64, 48).save(source, format="WEBP", lossless=True, xmp=xmp)
    report = inspect_metadata(source)
    assert report.error is None
    block = next(field for field in report.fields if field.key == "xmp:block")
    assert "properties read from first 256 KB" in block.value
    creator = next(field for field in report.fields if field.key == "xmp:dc:creator")
    assert creator.value == "CanaryAuthor"
    tool = next(field for field in report.fields if field.key == "xmp:xmp:creatortool")
    assert tool.value == "Canary & Tool"


def test_png_compressed_text_bomb_is_bounded(tmp_path: Path) -> None:
    from PIL import Image, PngImagePlugin

    source = tmp_path / "bomb.png"
    image = Image.new("RGB", (32, 32), (1, 2, 3))
    info = PngImagePlugin.PngInfo()
    info.add_text("Comment", "x" * (5 * 1024 * 1024), zip=True)
    image.save(source, format="PNG", pnginfo=info)
    started = time.monotonic()
    report = inspect_metadata(source)
    elapsed = time.monotonic() - started
    assert report.error is None
    assert elapsed < 10
    labels = " ".join(field.label for field in report.fields)
    assert "PNG text metadata (Comment)" in labels


def test_xmp_gps_coordinate_parsing_and_validation() -> None:
    assert _parse_xmp_coord("12,34.5N", latitude=True) == pytest.approx(12.575)
    assert _parse_xmp_coord("45,6,7.5W", latitude=False) == pytest.approx(-45.10208333, abs=1e-6)
    assert _parse_xmp_coord("-12.5", latitude=True) == pytest.approx(-12.5)
    assert _parse_xmp_coord("95N", latitude=True) is None
    assert _parse_xmp_coord("181E", latitude=False) is None
    assert _parse_xmp_coord("12,75N", latitude=True) is None
    assert _parse_xmp_coord("not-a-coordinate", latitude=True) is None


def test_compare_without_output_and_with_missing_output(tmp_path: Path) -> None:
    source = save_png(tmp_path / "image.png")
    pending = compare_metadata(source)
    assert pending.error is None
    assert pending.output_requested is False
    assert pending.after is None
    assert pending.removed_count == 0
    assert pending.rows and all(row.status == "Present" for row in pending.rows)
    assert "not cleaned yet" in pending.as_text()

    missing = compare_metadata(source, tmp_path / "missing-clean.png")
    assert missing.error and "Could not inspect cleaned output" in missing.error
    assert missing.after_error and "not found" in missing.after_error
    assert missing.removed_count == 0
    assert missing.remaining_count == 0
    assert missing.rows and all(row.status == "Not verified" for row in missing.rows)


def test_inspector_module_does_not_import_imagemath() -> None:
    env = {"PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, tracewiper.core.inspection; assert 'PIL.ImageMath' not in sys.modules",
        ],
        env={**__import__("os").environ, **env},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
