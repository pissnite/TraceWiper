"""Image cleaning and verification tests."""

from __future__ import annotations

import os
import threading
import zlib
from pathlib import Path

import pytest
from PIL import Image, ImageChops, ImageOps, ImageStat, PngImagePlugin, features

from media_factory import (
    base_image,
    canaries_present,
    exif_bytes,
    make_exif,
    save_apng,
    save_avif,
    save_bmp,
    save_gif,
    save_heic,
    save_jpeg,
    save_png,
    save_tiff,
    save_webp,
    temp_leftovers,
)
from tracewiper.core import clean_image, inspect_image_metadata, verify_image
from tracewiper.core.image_ops import (
    ImageCleanError,
    JPEG_REMOVABLE_MARKERS,
    PngChunk,
    _png_text_payload,
    _safe_zlib_decompress,
    PNG_KEEP_CHUNKS,
    WEBP_KEEP_CHUNKS,
    WEBP_METADATA_FLAGS,
    TIFF_FORBIDDEN_TAGS,
    parse_jpeg,
    parse_png,
    parse_webp,
)


def _mean_diff(a: Image.Image, b: Image.Image) -> float:
    diff = ImageChops.difference(a.convert("RGB"), b.convert("RGB"))
    return max(ImageStat.Stat(diff).mean)


def test_jpeg_lossless_clean_removes_all_traces(tmp_path: Path) -> None:
    source = save_jpeg(tmp_path / "photo.jpg")
    original_bytes = source.read_bytes()
    original_mtime = source.stat().st_mtime_ns
    found = inspect_image_metadata(source)
    assert any("EXIF" in name for name in found)
    assert "Comment" in found
    assert "Trailing data after image" in found

    outdir = tmp_path / "out"
    result = clean_image(source, outdir)

    assert result.success, result.error
    assert result.method == "lossless"
    assert result.output == outdir / "photo_clean.jpg"
    assert result.verification is not None and result.verification.verified
    assert result.removed
    # Original untouched
    assert source.read_bytes() == original_bytes
    assert source.stat().st_mtime_ns == original_mtime
    # No residual markers/trailing data/canaries
    segments, trailing = parse_jpeg(result.output.read_bytes())
    assert not [s for s in segments if s.marker != -1 and s.marker in JPEG_REMOVABLE_MARKERS]
    assert trailing == b""
    assert canaries_present(result.output.read_bytes()) == []
    assert temp_leftovers(outdir) == []
    # Lossless pixel data
    assert ImageChops.difference(Image.open(source).convert("RGB"), Image.open(result.output).convert("RGB")).getbbox() is None
    # Independent verification catches the dirty original
    dirty_report = verify_image(source)
    assert not dirty_report.verified
    assert dirty_report.issues


def test_jpeg_leading_data_before_soi_is_removed(tmp_path: Path) -> None:
    original = save_jpeg(tmp_path / "lead.jpg", trailing=True)
    raw = b"LEADING-CANARY-JUNK-BEFORE-SOI" + original.read_bytes()
    source = tmp_path / "leading.jpg"
    source.write_bytes(raw)
    assert b"LEADING-CANARY" in source.read_bytes()
    found = inspect_image_metadata(source)
    assert "Leading data before SOI" in found
    assert not verify_image(source).verified

    result = clean_image(source, tmp_path / "out")
    assert result.success, result.error
    assert result.method == "lossless"
    assert result.verification is not None and result.verification.verified
    out_raw = result.output.read_bytes()
    assert out_raw.startswith(b"\xff\xd8")
    assert canaries_present(out_raw, include=[b"LEADING-CANARY"]) == []
    assert "Leading data before SOI" in result.removed
    assert "Trailing data after image" in result.removed
    with Image.open(original) as a, Image.open(result.output) as b:
        assert ImageChops.difference(a.convert("RGB"), b.convert("RGB")).getbbox() is None


@pytest.mark.parametrize("orientation", list(range(2, 9)))
def test_jpeg_orientation_is_applied_physically(tmp_path: Path, orientation: int) -> None:
    source = save_jpeg(
        tmp_path / f"rot{orientation}.jpg",
        orientation=orientation,
        size=(128, 96),
        trailing=False,
    )
    result = clean_image(source, tmp_path / "out")
    assert result.success, result.error
    assert result.method == "lossless-rotate", result.method
    assert result.verification is not None and result.verification.verified

    with Image.open(source) as im:
        expected = ImageOps.exif_transpose(im).convert("RGB")
    with Image.open(result.output) as im:
        got = im.convert("RGB")
        assert len(im.getexif()) == 0
    assert got.size == expected.size
    assert _mean_diff(expected, got) < 3.0
    assert canaries_present(result.output.read_bytes()) == []
    segments, _ = parse_jpeg(result.output.read_bytes())
    assert not [s for s in segments if s.marker != -1 and s.marker in JPEG_REMOVABLE_MARKERS]


def test_jpeg_non_mcu_aligned_orientation_falls_back_to_reencode(tmp_path: Path) -> None:
    source = save_jpeg(tmp_path / "odd.jpg", orientation=6, size=(150, 110), trailing=False)
    result = clean_image(source, tmp_path / "out")
    assert result.success, result.error
    assert result.method == "reencoded"
    assert "lossy JPEG fallback" in result.message
    assert result.verification is not None and result.verification.verified
    with Image.open(source) as im:
        expected = ImageOps.exif_transpose(im).convert("RGB")
    with Image.open(result.output) as im:
        got = im.convert("RGB")
    assert got.size == (110, 150) == expected.size
    assert _mean_diff(expected, got) < 4.0
    segments, _ = parse_jpeg(result.output.read_bytes())
    # Pillow's JFIF APP0 header must be stripped too.
    assert not [s for s in segments if s.marker != -1 and s.marker in JPEG_REMOVABLE_MARKERS]
    assert canaries_present(result.output.read_bytes()) == []


def test_jpeg_orientation_without_jpegtran_uses_pillow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tracewiper.core.image_ops.jpegtran_path", lambda: None)
    source = save_jpeg(tmp_path / "rot.jpg", orientation=6, size=(128, 96), trailing=False)
    result = clean_image(source, tmp_path / "out")
    assert result.success, result.error
    assert result.method == "reencoded"
    with Image.open(source) as im:
        expected = ImageOps.exif_transpose(im).convert("RGB")
    with Image.open(result.output) as im:
        got = im.convert("RGB")
    assert got.size == expected.size
    assert _mean_diff(expected, got) < 4.0
    assert verify_image(result.output).verified


def test_png_lossless_clean_keeps_idat_and_drops_metadata(tmp_path: Path) -> None:
    source = save_png(tmp_path / "image.png")
    original_chunks, original_trailing = parse_png(source.read_bytes())
    assert original_trailing
    found = inspect_image_metadata(source)
    assert "EXIF (GPS/camera/timestamps)" in found
    assert "PNG text metadata" in found
    assert "ICC color profile" in found

    outdir = tmp_path / "out"
    result = clean_image(source, outdir)
    assert result.success, result.error
    assert result.method == "lossless"
    assert result.verification is not None and result.verification.verified
    out_chunks, trailing = parse_png(result.output.read_bytes())
    assert trailing == b""
    assert {c.ctype for c in out_chunks} <= PNG_KEEP_CHUNKS
    assert not [c for c in out_chunks if c.ctype not in PNG_KEEP_CHUNKS]
    original_idat = [c.payload for c in original_chunks if c.ctype == b"IDAT"]
    clean_idat = [c.payload for c in out_chunks if c.ctype == b"IDAT"]
    assert clean_idat == original_idat
    assert canaries_present(result.output.read_bytes()) == []
    assert ImageChops.difference(Image.open(source).convert("RGB"), Image.open(result.output).convert("RGB")).getbbox() is None
    assert temp_leftovers(outdir) == []
    assert not verify_image(source).verified


def test_apng_animation_survives_lossless_clean(tmp_path: Path) -> None:
    source = save_apng(tmp_path / "anim.png")
    result = clean_image(source, tmp_path / "out")
    assert result.success, result.error
    assert result.method == "lossless"
    chunks, trailing = parse_png(result.output.read_bytes())
    assert trailing == b""
    assert {c.ctype for c in chunks} <= PNG_KEEP_CHUNKS
    assert b"acTL" in {c.ctype for c in chunks}
    assert canaries_present(result.output.read_bytes()) == []
    with Image.open(result.output) as im:
        assert im.n_frames == 2
        im.seek(0)
        assert im.convert("RGB").getpixel((10, 10)) == (255, 0, 0)
        im.seek(1)
        assert im.convert("RGB").getpixel((10, 10)) == (0, 0, 255)


def test_webp_lossless_clean_removes_exif_xmp_icc_and_trailing(tmp_path: Path) -> None:
    source = save_webp(tmp_path / "image.webp")
    found = inspect_image_metadata(source)
    assert "EXIF (GPS/camera/timestamps)" in found
    assert "XMP" in found
    assert "ICC color profile" in found
    outdir = tmp_path / "out"
    result = clean_image(source, outdir)
    assert result.success, result.error
    assert result.method == "lossless"
    assert result.verification is not None and result.verification.verified
    chunks, trailing = parse_webp(result.output.read_bytes())
    assert trailing == b""
    assert {c.fourcc for c in chunks} <= WEBP_KEEP_CHUNKS
    vp8x = next(c for c in chunks if c.fourcc == b"VP8X")
    assert not (vp8x.payload[0] & WEBP_METADATA_FLAGS)
    assert canaries_present(result.output.read_bytes()) == []
    assert ImageChops.difference(Image.open(source).convert("RGB"), Image.open(result.output).convert("RGB")).getbbox() is None
    assert temp_leftovers(outdir) == []
    assert not verify_image(source).verified


def test_animated_webp_clean_preserves_frames(tmp_path: Path) -> None:
    source = save_webp(tmp_path / "anim.webp", animated=True)
    result = clean_image(source, tmp_path / "out")
    assert result.success, result.error
    assert result.method == "lossless"
    chunks, _ = parse_webp(result.output.read_bytes())
    assert b"ANIM" in {c.fourcc for c in chunks}
    assert b"EXIF" not in {c.fourcc for c in chunks}
    assert canaries_present(result.output.read_bytes()) == []
    with Image.open(result.output) as im:
        assert im.n_frames == 2
    assert verify_image(result.output).verified


def test_png_with_orientation_is_rotated_and_cleaned(tmp_path: Path) -> None:
    source = tmp_path / "rot.png"
    image = base_image(128, 96)
    image.save(source, format="PNG", exif=make_exif(6).tobytes())
    result = clean_image(source, tmp_path / "out")
    assert result.success, result.error
    assert result.method == "reencoded"
    assert result.verification is not None and result.verification.verified
    with Image.open(source) as im:
        expected = ImageOps.exif_transpose(im).convert("RGB")
    with Image.open(result.output) as im:
        got = im.convert("RGB")
        assert len(im.getexif()) == 0
    assert got.size == expected.size == (96, 128)
    assert _mean_diff(expected, got) == 0.0
    assert canaries_present(result.output.read_bytes()) == []


def test_webp_with_orientation_is_rotated_and_cleaned(tmp_path: Path) -> None:
    source = save_webp(tmp_path / "rot.webp", orientation=6, trailing=False)
    result = clean_image(source, tmp_path / "out")
    assert result.success, result.error
    assert result.method == "reencoded"
    assert result.verification is not None and result.verification.verified
    with Image.open(source) as im:
        expected = ImageOps.exif_transpose(im).convert("RGB")
    with Image.open(result.output) as im:
        got = im.convert("RGB")
        assert len(im.getexif()) == 0
    assert got.size == expected.size
    assert _mean_diff(expected, got) < 3.0
    assert canaries_present(result.output.read_bytes()) == []


def test_tiff_clean_removes_tags_and_icc(tmp_path: Path) -> None:
    source = save_tiff(tmp_path / "image.tif")
    found = inspect_image_metadata(source)
    assert "Image description" in found
    assert "Software" in found
    assert "Artist" in found
    result = clean_image(source, tmp_path / "out")
    assert result.success, result.error
    assert result.method == "reencoded"
    assert result.verification is not None and result.verification.verified
    with Image.open(result.output) as im:
        im.load()
        tags = dict(im.tag_v2)
        assert not [tag for tag in TIFF_FORBIDDEN_TAGS if tag in tags]
        assert "icc_profile" not in im.info
        assert ImageChops.difference(Image.open(source).convert("RGB"), im.convert("RGB")).getbbox() is None
    assert canaries_present(result.output.read_bytes()) == []
    assert not verify_image(source).verified


def test_multipage_tiff_clean_preserves_pages(tmp_path: Path) -> None:
    source = save_tiff(tmp_path / "multi.tif", pages=2)
    result = clean_image(source, tmp_path / "out")
    assert result.success, result.error
    assert result.verification is not None and result.verification.verified
    with Image.open(result.output) as im:
        assert im.n_frames == 2
        tags = dict(im.tag_v2)
        assert not [tag for tag in TIFF_FORBIDDEN_TAGS if tag in tags]
    assert canaries_present(result.output.read_bytes()) == []


def test_bmp_trailing_data_is_dropped(tmp_path: Path) -> None:
    source = save_bmp(tmp_path / "image.bmp")
    assert b"TRAILING-CANARY" in source.read_bytes()
    result = clean_image(source, tmp_path / "out")
    assert result.success, result.error
    assert result.verification is not None and result.verification.verified
    assert "Trailing data after image" in result.removed
    assert canaries_present(result.output.read_bytes()) == []
    with Image.open(source) as a, Image.open(result.output) as b:
        assert ImageChops.difference(a.convert("RGB"), b.convert("RGB")).getbbox() is None


def test_cmyk_jpeg_keeps_required_adobe_color_marker(tmp_path: Path) -> None:
    source = tmp_path / "cmyk.jpg"
    image = Image.new("CMYK", (128, 96))
    pixels = image.load()
    for y in range(96):
        for x in range(128):
            pixels[x, y] = ((x * 2) % 256, (y * 2) % 256, 80, 40)
    image.save(
        source,
        format="JPEG",
        quality=92,
        exif=exif_bytes(1),
        icc_profile=b"CanaryICC" * 20,
        comment=b"CanaryComment",
    )
    source_raw = source.read_bytes()
    assert b"Adobe" in source_raw

    result = clean_image(source, tmp_path / "out")
    assert result.success, result.error
    assert result.method == "lossless"
    assert result.verification is not None and result.verification.verified
    out_raw = result.output.read_bytes()
    assert b"Adobe" in out_raw
    assert canaries_present(out_raw) == []
    assert "Adobe APP14" not in result.removed
    segments, _ = parse_jpeg(out_raw)
    # The only APP segment allowed is the fixed 12-byte Adobe color marker.
    apps = [s for s in segments if s.marker in JPEG_REMOVABLE_MARKERS]
    assert len(apps) == 1 and apps[0].marker == 0xEE and len(apps[0].payload or b"") == 12
    with Image.open(source) as a, Image.open(result.output) as b:
        assert a.mode == "CMYK" and b.mode == "CMYK"
        assert ImageChops.difference(a.convert("RGB"), b.convert("RGB")).getbbox() is None
    assert verify_image(result.output).verified


def test_jpeg_strips_owner_serial_lens_and_device_exif(tmp_path: Path) -> None:
    source = tmp_path / "device.jpg"
    exif = make_exif(1)
    exif[0x0131] = "CanarySoftware"
    exif[0x013B] = "CanaryArtistOwner"
    exif[0x013C] = "CanaryHostComputer"
    exif[0x8298] = "CanaryCopyright"
    exif[0xA430] = "CanaryCameraOwner"
    exif[0xA431] = "CanaryBodySerial"
    exif[0xA432] = (24.0, 70.0, 1.8, 2.8)
    exif[0xA433] = "CanaryLensMake"
    exif[0xA434] = "CanaryLensModel"
    exif[0xA435] = "CanaryLensSerial"
    exif[0x9286] = b"ASCII\x00\x00\x00CanaryUserComment"
    base_image().save(
        source,
        format="JPEG",
        quality=92,
        exif=exif.tobytes(),
        icc_profile=b"CanaryICC" * 20,
        comment=b"CanaryComment",
    )
    source_raw = source.read_bytes()
    assert b"CanaryCameraOwner" in source_raw
    assert b"CanaryBodySerial" in source_raw
    assert not verify_image(source).verified

    result = clean_image(source, tmp_path / "out")
    assert result.success, result.error
    assert result.method == "lossless"
    assert result.verification is not None and result.verification.verified
    out_raw = result.output.read_bytes()
    assert canaries_present(out_raw) == []
    for needle in (b"CanaryCameraOwner", b"CanaryBodySerial", b"CanaryLensSerial", b"CanaryArtistOwner", b"CanaryHostComputer"):
        assert needle not in out_raw
    segments, trailing = parse_jpeg(out_raw)
    assert trailing == b""
    assert not [s for s in segments if s.marker != -1 and s.marker in JPEG_REMOVABLE_MARKERS]
    with Image.open(result.output) as im:
        assert len(im.getexif()) == 0


def test_raw_dng_is_decoded_to_clean_jpeg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import numpy as np
    import rawpy

    class FakeRaw:
        sizes = type("Sizes", (), {"width": 64, "height": 48})()

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def postprocess(self, **kwargs):
            assert kwargs.get("output_bps") == 8
            data = np.zeros((48, 64, 3), dtype=np.uint8)
            data[:, :] = (20, 120, 200)
            return data

    monkeypatch.setattr(rawpy, "imread", lambda path: FakeRaw())
    source = tmp_path / "photo.dng"
    source.write_bytes(b"fake-dng-for-unit-test")
    found = inspect_image_metadata(source)
    assert found  # generic RAW label when tifffile cannot parse the fake file

    result = clean_image(source, tmp_path / "out")
    assert result.success, result.error
    assert result.method == "raw-reencoded"
    assert result.output == tmp_path / "out" / "photo_clean.jpg"
    assert result.verification is not None and result.verification.verified
    assert "RAW/DNG" in result.message and "JPEG" in result.message
    with Image.open(result.output) as im:
        assert im.size == (64, 48)
        assert im.mode == "RGB"
        assert len(im.getexif()) == 0
    assert canaries_present(result.output.read_bytes()) == []


@pytest.mark.skipif(
    not os.environ.get("TRACEWIPER_DNG_SAMPLE"),
    reason="set TRACEWIPER_DNG_SAMPLE to a real DNG/RAW file to run",
)
def test_real_dng_clean_removes_all_raw_metadata(tmp_path: Path) -> None:
    source = Path(os.environ["TRACEWIPER_DNG_SAMPLE"]).expanduser()
    if not source.is_file():
        pytest.skip("TRACEWIPER_DNG_SAMPLE does not exist")
    found = inspect_image_metadata(source)
    for label in (
        "Original raw file name",
        "Preview/editing application info",
        "Raw image digest",
        "MakerNotes (vendor camera metadata)",
        "Embedded preview image",
        "Camera make/model",
        "Camera/lens identifiers",
        "Software/timestamps",
        "XMP metadata",
        "Author/owner metadata",
        "EXIF/GPS metadata",
    ):
        assert label in found, (label, found)

    result = clean_image(source, tmp_path / "out")
    assert result.success, result.error
    assert result.method == "raw-reencoded"
    assert result.output == tmp_path / "out" / f"{source.stem}_clean.jpg"
    assert result.verification is not None and result.verification.verified
    assert result.verification.checks["xattrs_clean"] is True
    for label in ("Original raw file name", "Preview/editing application info", "Raw image digest", "MakerNotes (vendor camera metadata)", "Embedded preview image"):
        assert label in result.removed, (label, result.removed)
    out_raw = result.output.read_bytes()
    assert out_raw.startswith(b"\xff\xd8")
    segments, trailing = parse_jpeg(out_raw)
    assert trailing == b""
    assert not [s for s in segments if s.marker != -1 and s.marker in JPEG_REMOVABLE_MARKERS]
    for needle in (b"OriginalRawFileName", b"PreviewApplication", b"MakerNote", b"Adobe DNG", b"OriginalRawFileDigest", b"OpcodeList"):
        assert needle not in out_raw
    with Image.open(result.output) as im:
        assert im.mode == "RGB"
        assert im.size[0] > 1000 and im.size[1] > 1000
        assert len(im.getexif()) == 0


def test_png_xmp_only_orientation_is_applied(tmp_path: Path) -> None:
    source = tmp_path / "xmp_rot.png"
    image = base_image(128, 96)
    info = PngImagePlugin.PngInfo()
    info.add_itxt("XML:com.adobe.xmp", '<x:xmpmeta><rdf:Description tiff:Orientation="6"/></x:xmpmeta>')
    image.save(source, format="PNG", pnginfo=info)
    result = clean_image(source, tmp_path / "out")
    assert result.success, result.error
    assert result.method == "reencoded"
    assert result.verification is not None and result.verification.verified
    with Image.open(result.output) as im:
        assert im.size == (96, 128)
        assert len(im.getexif()) == 0
    assert b"xmpmeta" not in result.output.read_bytes()


def test_webp_xmp_only_orientation_is_applied(tmp_path: Path) -> None:
    source = tmp_path / "xmp_rot.webp"
    image = base_image(128, 96)
    xmp = b'<x:xmpmeta><rdf:Description tiff:Orientation="6"/></x:xmpmeta>'
    image.save(source, format="WEBP", lossless=True, xmp=xmp)
    result = clean_image(source, tmp_path / "out")
    assert result.success, result.error
    assert result.method == "reencoded"
    assert result.verification is not None and result.verification.verified
    with Image.open(result.output) as im:
        assert im.size == (96, 128)
        assert len(im.getexif()) == 0
    assert b"xmpmeta" not in result.output.read_bytes()


def test_truncated_jpeg_fails_cleanly(tmp_path: Path) -> None:
    original = save_jpeg(tmp_path / "full.jpg", trailing=False)
    raw = original.read_bytes()
    eoi = raw.rfind(b"\xff\xd9")
    assert eoi > 0
    source = tmp_path / "truncated.jpg"
    source.write_bytes(raw[:eoi])  # cut off EOI and any entropy tail
    outdir = tmp_path / "out"
    result = clean_image(source, outdir)
    assert not result.success
    assert result.output is None
    assert "truncated" in (result.error or "").lower() or "verif" in (result.error or "").lower()
    assert not outdir.exists() or list(outdir.iterdir()) == []


def _app14_segment(payload: bytes) -> bytes:
    return b"\xff\xee" + (len(payload) + 2).to_bytes(2, "big") + payload


def _insert_segments(raw: bytes, segments: list[bytes]) -> bytes:
    return raw[:2] + b"".join(segments) + raw[2:]


def test_three_component_canonical_adobe_app14_is_stripped(tmp_path: Path) -> None:
    original = save_jpeg(tmp_path / "rgb.jpg", trailing=False)
    raw = original.read_bytes()
    # A 12-byte Adobe APP14 on a three-component RGB JPEG is not required and
    # is stripped so only four-component CMYK/YCCK JPEGs keep the color marker.
    app14 = _app14_segment(b"Adobe\x00\x64\x00\x00\x00\x00\x01")
    source = tmp_path / "rgb_app14.jpg"
    source.write_bytes(_insert_segments(raw, [app14]))
    assert "Adobe APP14" in inspect_image_metadata(source)
    result = clean_image(source, tmp_path / "out")
    assert result.success, result.error
    assert result.method == "lossless"
    assert result.verification is not None and result.verification.verified
    assert "Adobe APP14" in result.removed
    out_raw = result.output.read_bytes()
    assert b"Adobe" not in out_raw
    assert canaries_present(out_raw) == []


@pytest.mark.parametrize(
    "payload",
    [
        b"AdobeUSER-ID",                       # 12 bytes, invalid version/flags/transform
        b"Adobe\x00\x65\x00\x00\x00\x00\x02",  # altered version
        b"Adobe\x00\x64\x00\x01\x00\x00\x02",  # non-zero flags0
        b"Adobe\x00\x64\x00\x00\x00\x01\x02",  # non-zero flags1
        b"Adobe\x00\x64\x00\x00\x00\x00\x03",  # invalid transform
        b"Adobe\x00\x64\x00\x00\x00\x00\x02CANARY",  # oversized payload
    ],
)
def test_noncanonical_adobe_app14_payloads_are_stripped(tmp_path: Path, payload: bytes) -> None:
    original = save_jpeg(tmp_path / "rgb.jpg", trailing=False)
    source = tmp_path / "rgb_bad_app14.jpg"
    source.write_bytes(_insert_segments(original.read_bytes(), [_app14_segment(payload)]))
    assert not verify_image(source).verified
    result = clean_image(source, tmp_path / "out")
    assert result.success, result.error
    out_raw = result.output.read_bytes()
    assert b"Adobe" not in out_raw
    assert b"CANARY" not in out_raw
    assert canaries_present(out_raw) == []
    assert verify_image(result.output).verified


def test_multiple_canonical_cmyk_app14_segments_are_reduced_to_one(tmp_path: Path) -> None:
    source = tmp_path / "cmyk_dup.jpg"
    image = Image.new("CMYK", (128, 96), (10, 80, 140, 30))
    image.save(source, format="JPEG", quality=90)
    canonical = _app14_segment(b"Adobe\x00\x64\x00\x00\x00\x00\x02")
    raw = source.read_bytes()
    source.write_bytes(_insert_segments(raw, [canonical, canonical]))
    result = clean_image(source, tmp_path / "out")
    assert result.success, result.error
    out_segments, _ = parse_jpeg(result.output.read_bytes())
    app14s = [s for s in out_segments if s.marker == 0xEE]
    assert len(app14s) == 1
    assert verify_image(result.output).verified

    # Verification independently rejects a duplicate canonical marker.
    tampered = tmp_path / "dup_clean.jpg"
    tampered.write_bytes(_insert_segments(result.output.read_bytes(), [canonical]))
    report = verify_image(tampered)
    assert not report.verified
    assert any("Multiple Adobe APP14" in issue for issue in report.issues)


def test_gif_trailing_data_ending_in_semicolon_is_rejected(tmp_path: Path) -> None:
    source = save_gif(tmp_path / "anim.gif", animated=True)
    result = clean_image(source, tmp_path / "out")
    assert result.success, result.error
    assert verify_image(result.output).verified
    tampered = tmp_path / "tampered.gif"
    tampered.write_bytes(result.output.read_bytes() + b"junk;")
    report = verify_image(tampered)
    assert not report.verified
    assert any("GIF trailing" in issue for issue in report.issues)


def test_png_text_decompression_is_bounded(tmp_path: Path) -> None:
    # 5 MB of zeroes compresses tiny; the cap must reject it instead of allocating.
    compressed = zlib.compress(b"A" * 5_000_000)
    assert _safe_zlib_decompress(compressed) is None
    chunk = PngChunk(b"zTXt", b"", b"XML:com.adobe.xmp\x00\x00" + compressed)
    assert _png_text_payload(chunk) is None
    # Normal XMP under the cap still parses.
    ok = zlib.compress(b'<x:xmpmeta tiff:Orientation="6"/>')
    chunk_ok = PngChunk(b"zTXt", b"", b"XML:com.adobe.xmp\x00\x00" + ok)
    parsed = _png_text_payload(chunk_ok)
    assert parsed is not None and parsed[0] == "XML:com.adobe.xmp"


def test_jpeg_xmp_only_orientation_is_applied(tmp_path: Path) -> None:
    base = tmp_path / "base.jpg"
    base_image(128, 96).save(base, format="JPEG", quality=92)
    raw = base.read_bytes()
    xmp = b'<x:xmpmeta><rdf:Description tiff:Orientation="6"/></x:xmpmeta>'
    payload = b"http://ns.adobe.com/xap/1.0/\x00" + xmp
    segment = b"\xff\xe1" + (len(payload) + 2).to_bytes(2, "big") + payload
    source = tmp_path / "xmp_rot.jpg"
    source.write_bytes(raw[:2] + segment + raw[2:])
    result = clean_image(source, tmp_path / "out")
    assert result.success, result.error
    assert result.method in ("lossless-rotate", "reencoded")
    assert result.verification is not None and result.verification.verified
    with Image.open(result.output) as im:
        assert im.size == (96, 128)
        assert len(im.getexif()) == 0
    assert b"xmpmeta" not in result.output.read_bytes()


def test_verification_failure_never_publishes_final_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tracewiper.core.models import VerificationReport

    source = save_png(tmp_path / "image.png")
    outdir = tmp_path / "out"
    monkeypatch.setattr(
        "tracewiper.core.image_ops.verify_image",
        lambda path: VerificationReport(verified=False, issues=["forced failure"]),
    )
    result = clean_image(source, outdir)
    assert not result.success
    assert result.output is None
    assert "forced failure" in (result.error or "")
    assert list(outdir.iterdir()) == []  # no temp file and no unverified final file


def test_filesystem_origin_xattrs_are_rejected_and_outputs_have_none(tmp_path: Path) -> None:
    import os

    source = save_png(tmp_path / "origin.png")
    try:
        os.setxattr(source, "user.xdg.origin.url", b"https://example.invalid/private-source")
    except OSError:
        pytest.skip("filesystem does not support user xattrs")
    dirty = verify_image(source)
    assert not dirty.verified
    assert any("xattr" in issue for issue in dirty.issues)
    assert dirty.checks["xattrs_clean"] is False

    result = clean_image(source, tmp_path / "out")
    assert result.success, result.error
    assert result.verification is not None and result.verification.verified
    assert result.verification.checks["xattrs_clean"] is True
    assert os.listxattr(result.output) == []


def test_output_permissions_respect_umask(tmp_path: Path) -> None:
    import os
    import stat

    source = save_png(tmp_path / "image.png")
    mask = os.umask(0)
    os.umask(mask)
    result = clean_image(source, tmp_path / "out")
    assert result.success, result.error
    mode = stat.S_IMODE(result.output.stat().st_mode)
    assert mode == (0o666 & ~mask)


def test_gif_animation_and_comments_are_cleaned(tmp_path: Path) -> None:
    source = save_gif(tmp_path / "anim.gif", animated=True)
    assert b"CanaryGIFComment" in source.read_bytes()
    result = clean_image(source, tmp_path / "out")
    assert result.success, result.error
    assert result.method == "reencoded"
    assert result.verification is not None and result.verification.verified
    assert canaries_present(result.output.read_bytes()) == []
    with Image.open(result.output) as im:
        assert im.n_frames == 2
        assert not im.info.get("comment")
    assert not verify_image(source).verified


@pytest.mark.skipif(not features.check("avif"), reason="Pillow build has no AVIF support")
def test_avif_clean_removes_exif(tmp_path: Path) -> None:
    source = save_avif(tmp_path / "image.avif")
    assert canaries_present(source.read_bytes())
    result = clean_image(source, tmp_path / "out")
    assert result.success, result.error
    assert result.method == "reencoded"
    assert result.verification is not None and result.verification.verified
    assert canaries_present(result.output.read_bytes()) == []
    with Image.open(result.output) as im:
        assert im.size == (160, 120)
        assert len(im.getexif()) == 0


def test_heic_clean_removes_exif(tmp_path: Path) -> None:
    pytest.importorskip("pillow_heif")
    source = save_heic(tmp_path / "image.heic")
    assert canaries_present(source.read_bytes())
    result = clean_image(source, tmp_path / "out")
    assert result.success, result.error
    assert result.method == "reencoded"
    assert result.verification is not None and result.verification.verified
    assert canaries_present(result.output.read_bytes()) == []
    with Image.open(result.output) as im:
        assert im.size == (160, 120)


def test_collision_naming_never_overwrites(tmp_path: Path) -> None:
    source = save_png(tmp_path / "same.png")
    outdir = tmp_path / "out"
    first = clean_image(source, outdir)
    second = clean_image(source, outdir)
    assert first.success and second.success
    assert first.output.name == "same_clean.png"
    assert second.output.name == "same_clean_2.png"
    assert first.output.read_bytes() != b""
    assert second.output.read_bytes() != b""


def test_corrupt_image_fails_cleanly_without_leftovers(tmp_path: Path) -> None:
    source = tmp_path / "broken.jpg"
    source.write_bytes(b"this is definitely not a jpeg")
    outdir = tmp_path / "out"
    result = clean_image(source, outdir)
    assert not result.success
    assert result.output is None
    assert result.error
    assert source.read_bytes() == b"this is definitely not a jpeg"
    assert list(outdir.iterdir()) == []


def test_corrupt_png_fails_cleanly(tmp_path: Path) -> None:
    source = tmp_path / "broken.png"
    source.write_bytes(b"\x89PNG\r\n\x1a\n" + b"garbage")
    outdir = tmp_path / "out"
    result = clean_image(source, outdir)
    assert not result.success
    assert list(outdir.iterdir()) == []


def test_pre_canceled_image_clean_does_nothing(tmp_path: Path) -> None:
    source = save_png(tmp_path / "image.png")
    outdir = tmp_path / "out"
    cancel = threading.Event()
    cancel.set()
    result = clean_image(source, outdir, cancel_event=cancel)
    assert result.canceled
    assert result.output is None
    assert not outdir.exists() or list(outdir.iterdir()) == []


def test_missing_image_reports_error(tmp_path: Path) -> None:
    result = clean_image(tmp_path / "missing.png", tmp_path / "out")
    assert not result.success
    assert "does not exist" in (result.error or "")


def test_webp_truncated_or_partial_riff_is_rejected(tmp_path: Path) -> None:
    source = save_webp(tmp_path / "image.webp", trailing=False)
    raw = source.read_bytes()
    # Declared RIFF size exceeds the available bytes.
    truncated = tmp_path / "truncated.webp"
    declared = int.from_bytes(raw[4:8], "little")
    bad = bytearray(raw)
    bad[4:8] = (declared + 100).to_bytes(4, "little")
    truncated.write_bytes(bad)
    with pytest.raises(ImageCleanError):
        parse_webp(bytes(bad))
    result = clean_image(truncated, tmp_path / "out")
    assert not result.success

    # Residual partial chunk header inside the declared RIFF payload.
    partial = bytearray(raw)
    partial.extend(b"ABCD\x01")  # 5 bytes: less than a chunk header
    partial[4:8] = (len(partial) - 8).to_bytes(4, "little")
    with pytest.raises(ImageCleanError):
        parse_webp(bytes(partial))
    partial_path = tmp_path / "partial.webp"
    partial_path.write_bytes(partial)
    assert not clean_image(partial_path, tmp_path / "out2").success


def test_xattr_inspection_error_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken_listxattr(path):
        raise OSError("xattr read denied")

    monkeypatch.setattr("tracewiper.core.tools.os.listxattr", broken_listxattr)
    source = save_png(tmp_path / "image.png")
    report = verify_image(source)
    assert not report.verified
    assert report.checks["xattrs_clean"] == "inconclusive"
    assert any("xattr" in issue.lower() for issue in report.issues)
    result = clean_image(source, tmp_path / "out")
    assert not result.success
    assert result.output is None
    assert not (tmp_path / "out").exists() or list((tmp_path / "out").iterdir()) == []


def test_oversized_sparse_image_is_rejected_before_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tracewiper.core.image_ops.MAX_IMAGE_INPUT_BYTES", 1024)
    source = tmp_path / "huge.jpg"
    with open(source, "wb") as handle:
        handle.truncate(2048)  # sparse file; reading it would still cost bytes
    result = clean_image(source, tmp_path / "out")
    assert not result.success
    assert "too large" in (result.error or "").lower()
    report = verify_image(source)
    assert not report.verified
    assert any("too large" in issue.lower() for issue in report.issues)


def test_multiframe_memory_budget_checked_before_decode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tracewiper.core.image_ops.MAX_MULTIFRAME_PIXELS", 1000)
    source = save_gif(tmp_path / "anim.gif", animated=True)
    result = clean_image(source, tmp_path / "out")
    assert not result.success
    assert "too large" in (result.error or "").lower()
    assert not (tmp_path / "out").exists() or list((tmp_path / "out").iterdir()) == []


def test_publish_validates_inode_and_falls_back_atomically(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import errno
    import os

    from tracewiper.core import constants

    dest_dir = tmp_path / "out"
    dest_dir.mkdir()
    tmp_file = tmp_path / "temp.bin"
    tmp_file.write_bytes(b"verified-content")
    expected = os.lstat(tmp_file)
    replacement = tmp_path / "replacement.bin"
    replacement.write_bytes(b"attacker-content")
    os.replace(replacement, tmp_file)
    with pytest.raises(OSError, match="replaced"):
        constants.publish_output(tmp_file, dest_dir, "clip", "_clean", ".png", expected_stat=expected)
    assert list(dest_dir.iterdir()) == []

    def no_hardlinks(src, dst, **kwargs):
        raise OSError(errno.EOPNOTSUPP, "hard links unsupported")

    monkeypatch.setattr(constants.os, "link", no_hardlinks)
    tmp_file.write_bytes(b"fallback-content")
    expected = os.lstat(tmp_file)
    first = constants.publish_output(tmp_file, dest_dir, "clip", "_clean", ".png", expected_stat=expected)
    assert first.read_bytes() == b"fallback-content"
    assert not tmp_file.exists()
    tmp_file.write_bytes(b"second-content")
    expected = os.lstat(tmp_file)
    second = constants.publish_output(tmp_file, dest_dir, "clip", "_clean", ".png", expected_stat=expected)
    assert second.name == "clip_clean_2.png"
    assert second.read_bytes() == b"second-content"
    assert not [p for p in dest_dir.iterdir() if p.name.startswith(".tracewiper-")]


def test_lossless_png_strip_does_not_touch_pixels_or_original(tmp_path: Path) -> None:
    source = save_png(tmp_path / "keep.png")
    before = source.read_bytes()
    result = clean_image(source)
    assert result.success
    assert result.output == tmp_path / "keep_clean.png"
    assert source.read_bytes() == before
    with Image.open(result.output) as im:
        assert im.size == (160, 120)


def test_inspect_failure_uses_explicit_sentinel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tracewiper.core import image_ops

    corrupt = tmp_path / "corrupt.jpg"
    corrupt.write_bytes(b"\xff\xd8\xff\xe0\x00\x10")
    assert image_ops.INSPECT_FAILED_LABEL in inspect_image_metadata(corrupt)

    source = save_bmp(tmp_path / "image.bmp")
    monkeypatch.setattr(
        image_ops,
        "_pillow_metadata_names",
        lambda *args, **kwargs: [image_ops.INSPECT_FAILED_LABEL],
    )
    result = clean_image(source, tmp_path / "out")
    assert result.success, result.error
    assert image_ops.INSPECT_FAILED_LABEL in result.removed
    assert "Could not inspect" in result.message


def test_jpeg_nonstructural_marker_is_removed_and_audited(tmp_path: Path) -> None:
    source = save_jpeg(tmp_path / "dnl.jpg", trailing=False)
    raw = source.read_bytes()
    # DNL (0xFFDC) is not a structural marker and must be stripped, not copied.
    dirty = tmp_path / "dnl_dirty.jpg"
    dirty.write_bytes(raw[:2] + b"\xff\xdc\x00\x0bDNLCANARY" + raw[2:])
    assert not verify_image(dirty).verified
    result = clean_image(dirty, tmp_path / "out")
    assert result.success, result.error
    assert result.verification is not None and result.verification.verified
    assert b"DNLCANARY" not in result.output.read_bytes()


def test_stale_workdirs_are_swept(tmp_path: Path) -> None:
    import os
    import time

    from tracewiper.core import constants

    dest = tmp_path / "out"
    dest.mkdir()
    old_dir = dest / ".tracewiper-old"
    old_dir.mkdir()
    old_stage = dest / ".tracewiper-stage-old"
    old_stage.write_bytes(b"partial")
    fresh_dir = dest / ".tracewiper-fresh"
    fresh_dir.mkdir()
    stale = time.time() - constants.STALE_WORKDIR_AGE_SECONDS - 60
    os.utime(old_dir, (stale, stale))
    os.utime(old_stage, (stale, stale))
    constants.sweep_stale_workdirs(dest)
    assert not old_dir.exists()
    assert not old_stage.exists()
    assert fresh_dir.exists()


def test_process_file_rejects_changed_source_inode(tmp_path: Path) -> None:
    from tracewiper.core import Action, process_file

    source = save_png(tmp_path / "image.png")
    result = process_file(source, Action.CLEAN, output_dir=tmp_path / "out", expected_stat=(0, 0))
    assert not result.success
    assert "changed since it was added" in (result.error or "")
    assert not (tmp_path / "out").exists()


def test_private_source_permissions_are_preserved(tmp_path: Path) -> None:
    import stat

    source = save_png(tmp_path / "private.png")
    os.chmod(source, 0o600)
    result = clean_image(source, tmp_path / "out")
    assert result.success, result.error
    assert stat.S_IMODE(result.output.stat().st_mode) == 0o600


def test_make_temp_in_refuses_planted_symlink(tmp_path: Path) -> None:
    from tracewiper.core.image_ops import _make_temp_in

    work = tmp_path / "work"
    work.mkdir()
    target = tmp_path / "target.txt"
    target.write_text("do not overwrite")
    (work / "output.png").symlink_to(target)
    with pytest.raises(FileExistsError):
        _make_temp_in(work, ".png")
    assert target.read_text() == "do not overwrite"


def test_tiff_verification_fails_closed_without_tifffile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clean = tmp_path / "clean.tiff"
    Image.new("RGB", (16, 16), (1, 2, 3)).save(clean, format="TIFF")
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "tifffile":
            raise ImportError("blocked for test")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    report = verify_image(clean)
    assert not report.verified
    assert any("tifffile" in issue for issue in report.issues)


def test_default_image_limits_and_error_message(tmp_path: Path) -> None:
    from tracewiper.core import image_ops

    assert image_ops.MAX_IMAGE_INPUT_BYTES == 256 * 1024 * 1024
    assert image_ops.MAX_IMAGE_OUTPUT_BYTES == 512 * 1024 * 1024
    source = tmp_path / "huge.png"
    with open(source, "wb") as handle:
        handle.truncate(image_ops.MAX_IMAGE_INPUT_BYTES + 1)
    result = clean_image(source, tmp_path / "out")
    assert not result.success
    assert "limit: 256 MB compressed input" in (result.error or "")


def test_temp_writes_never_follow_planted_symlink(tmp_path: Path) -> None:
    from tracewiper.core.constants import write_temp_bytes

    temp = tmp_path / "output.bin"
    temp.write_bytes(b"initial")
    target = tmp_path / "target.txt"
    target.write_text("safe")
    temp.unlink()
    temp.symlink_to(target)
    with pytest.raises(OSError):
        write_temp_bytes(temp, b"overwrite")
    assert target.read_text() == "safe"
