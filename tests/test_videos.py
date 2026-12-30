"""Video cleaning, conversion, verification, and demo-file tests."""

from __future__ import annotations

import hashlib
import os
import subprocess
import threading
import time
from pathlib import Path

import pytest

from media_factory import (
    canaries_present,
    decode_ok,
    ffmpeg,
    ffprobe,
    frame_hashes,
    make_full_mp4,
    make_video,
    primary_video_stream,
    rotation_of,
    temp_leftovers,
)
from tracewiper.core import (
    Action,
    clean_video,
    convert_video,
    inspect_video_metadata,
    process_file,
    verify_video,
)
from tracewiper.core import video_ops
from tracewiper.core.video_ops import ALLOWED_FORMAT_TAGS

GENERIC_ENCODER_NEEDLES = [b"Lavc", b"Lavf", b"x264"]


def _streams_by_type(probe: dict, codec_type: str) -> list[dict]:
    return [s for s in probe.get("streams", []) if s.get("codec_type") == codec_type]


def _format_tag_keys(probe: dict) -> set[str]:
    return set((probe.get("format", {}).get("tags") or {}).keys())


def test_inspect_full_mp4_source_finds_all_trace_categories(tmp_path: Path) -> None:
    source = make_full_mp4(tmp_path / "full.mp4")
    found = inspect_video_metadata(source)
    assert any("GPS" in name for name in found)
    assert any("Title" in name for name in found)
    assert "Chapters" in found
    assert "Embedded cover art" in found
    assert "Data/timecode tracks" in found
    probe = ffprobe(source)
    assert len(probe.get("chapters", [])) == 2
    assert len(_streams_by_type(probe, "video")) == 2  # primary + attached cover
    assert any(s.get("disposition", {}).get("attached_pic") for s in probe["streams"])
    assert _streams_by_type(probe, "data")


def test_inspect_mov_finds_camera_gps_and_title_tags(tmp_path: Path) -> None:
    source = make_video(tmp_path / "clip.mov", vcodec="h264", acodec="aac", metadata=True)
    found = inspect_video_metadata(source)
    assert any("GPS" in name for name in found)
    assert any("Camera" in name for name in found)
    assert any("Title" in name for name in found)


def test_clean_full_mp4_lossless_is_verified_and_pixel_identical(tmp_path: Path) -> None:
    source = make_full_mp4(tmp_path / "full.mp4")
    original_bytes = source.read_bytes()
    original_mtime = source.stat().st_mtime_ns
    outdir = tmp_path / "out"

    result = clean_video(source, outdir, deep_clean=False)

    assert result.success, result.error
    assert result.method == "lossless"
    assert result.output == outdir / "full_clean.mp4"
    assert result.verification is not None and result.verification.verified
    assert result.verification.stream_check == "sei_free"
    assert result.removed
    # Original untouched
    assert source.read_bytes() == original_bytes
    assert source.stat().st_mtime_ns == original_mtime
    assert temp_leftovers(outdir) == []
    # Independent audit of dirty source fails
    dirty = verify_video(source)
    assert not dirty.verified
    joined = " ".join(dirty.issues)
    assert "Container tags remain" in joined
    assert "Stream tags remain" in joined
    assert "chapter" in joined
    assert "cover art" in joined
    assert "Extra data" in joined
    # Output structure
    probe = ffprobe(result.output)
    assert _format_tag_keys(probe) <= ALLOWED_FORMAT_TAGS
    assert not probe.get("chapters")
    assert len(_streams_by_type(probe, "video")) == 1
    assert len(_streams_by_type(probe, "audio")) == 1
    assert not _streams_by_type(probe, "data")
    assert not any(s.get("disposition", {}).get("attached_pic") for s in probe["streams"])
    assert _streams_by_type(probe, "video")[0]["codec_name"] == "h264"
    assert _streams_by_type(probe, "audio")[0]["codec_name"] == "aac"
    # No canary strings or encoder metadata remain in the bytes
    raw = result.output.read_bytes()
    assert canaries_present(raw, include=GENERIC_ENCODER_NEEDLES + [b"CanaryChapter"]) == []
    # Lossless video is copied bit-for-bit; audio is re-encoded to fresh AAC
    # because in-band audio bitstream metadata cannot be structurally audited.
    assert frame_hashes(source, "v:0") == frame_hashes(result.output, "v:0")
    assert "re-encodes audio to fresh AAC" in result.message
    assert decode_ok(result.output)


def test_clean_full_mp4_deep_removes_everything(tmp_path: Path) -> None:
    source = make_full_mp4(tmp_path / "full.mp4")
    original_bytes = source.read_bytes()
    outdir = tmp_path / "out"

    result = clean_video(source, outdir, deep_clean=True)

    assert result.success, result.error
    assert result.method == "deep"
    assert result.output == outdir / "full_clean.mp4"
    assert result.verification is not None and result.verification.verified
    assert result.verification.stream_check == "sei_free"
    assert source.read_bytes() == original_bytes
    assert temp_leftovers(outdir) == []
    probe = ffprobe(result.output)
    assert _format_tag_keys(probe) <= ALLOWED_FORMAT_TAGS
    assert not probe.get("chapters")
    assert [s["codec_type"] for s in probe["streams"]] == ["video", "audio"]
    video = primary_video_stream(probe)
    assert video["codec_name"] == "h264"
    assert video["width"] == 160 and video["height"] == 120
    assert _streams_by_type(probe, "audio")[0]["codec_name"] == "aac"
    assert abs(float(probe["format"]["duration"]) - 1.0) < 0.15
    raw = result.output.read_bytes()
    assert canaries_present(raw, include=GENERIC_ENCODER_NEEDLES) == []
    assert decode_ok(result.output)


def test_clean_full_mp4_with_bundled_static_ffmpeg(tmp_path: Path, static_ffmpeg_env: None) -> None:
    source = make_full_mp4(tmp_path / "full.mp4")
    outdir = tmp_path / "out"

    lossless = clean_video(source, outdir, deep_clean=False)
    assert lossless.success, lossless.error
    assert lossless.method == "lossless"
    assert lossless.verification is not None and lossless.verification.verified
    raw_lossless = lossless.output.read_bytes()
    assert canaries_present(raw_lossless, include=[b"CanaryChapter"]) == []

    deep = clean_video(source, outdir, deep_clean=True)
    assert deep.success, deep.error
    assert deep.method == "deep"
    assert deep.verification is not None and deep.verification.verified
    assert deep.verification.stream_check == "sei_free"
    raw_deep = deep.output.read_bytes()
    assert canaries_present(raw_deep, include=GENERIC_ENCODER_NEEDLES) == []
    assert decode_ok(deep.output)
    assert temp_leftovers(outdir) == []


def test_clean_mkv_and_webm_fall_back_with_bundled_static_ffmpeg(tmp_path: Path, static_ffmpeg_env: None) -> None:
    mkv = make_video(tmp_path / "clip.mkv", vcodec="h264", acodec="aac")
    webm = make_video(tmp_path / "clip.webm", vcodec="vp9", acodec="opus")
    outdir = tmp_path / "out"
    for source in (mkv, webm):
        result = clean_video(source, outdir, deep_clean=False)
        assert result.success, result.error
        # Lossless remux is structurally audited only for MP4/MOV-family files;
        # Matroska/WebM automatically fall back to a clean MP4.
        assert result.method == "deep-fallback", (result.method, result.fallback_reason)
        assert result.fallback_reason and "MP4/MOV" in result.fallback_reason
        assert result.output.suffix == ".mp4"
        assert result.verification is not None and result.verification.verified
        probe = ffprobe(result.output)
        assert _streams_by_type(probe, "video")[0]["codec_name"] == "h264"
        assert _streams_by_type(probe, "audio")[0]["codec_name"] == "aac"
        assert canaries_present(result.output.read_bytes()) == []
    assert temp_leftovers(outdir) == []


# ---------------------------------------------------------------------------
# Attached demo MOV
# ---------------------------------------------------------------------------


def test_demo_mov_lossless_clean_preserves_rotation_and_frames(tmp_path: Path, demo_mov: Path) -> None:
    source_probe = ffprobe(demo_mov)
    source_video = primary_video_stream(source_probe)
    assert rotation_of(source_video) == -90
    source_duration = float(source_probe["format"]["duration"])
    original_bytes = demo_mov.read_bytes()

    outdir = tmp_path / "out"
    result = clean_video(demo_mov, outdir, deep_clean=False)

    assert result.success, result.error
    assert result.method == "lossless"
    assert result.output == outdir / f"{demo_mov.stem}_clean.mov"
    assert result.verification is not None and result.verification.verified
    assert result.verification.stream_check == "sei_free"
    assert demo_mov.read_bytes() == original_bytes
    assert temp_leftovers(outdir) == []
    probe = ffprobe(result.output)
    video = primary_video_stream(probe)
    assert video["codec_name"] == "h264"
    assert rotation_of(video) == -90
    assert video["width"] == source_video["width"] and video["height"] == source_video["height"]
    assert abs(float(probe["format"]["duration"]) - source_duration) < 0.05
    assert _streams_by_type(probe, "audio")[0]["codec_name"] == "aac"
    assert _format_tag_keys(probe) <= ALLOWED_FORMAT_TAGS
    raw = result.output.read_bytes()
    assert b"Core Media" not in raw
    if b"Lavc" not in original_bytes:
        assert b"Lavc" not in raw
    if b"x264" not in original_bytes:
        assert b"x264" not in raw
    assert frame_hashes(demo_mov, "v:0") == frame_hashes(result.output, "v:0")
    assert "re-encodes audio to fresh AAC" in result.message
    assert decode_ok(result.output)


def test_demo_mov_deep_clean_rotates_physically_and_preserves_hdr(tmp_path: Path, demo_mov: Path) -> None:
    source_probe = ffprobe(demo_mov)
    source_duration = float(source_probe["format"]["duration"])
    outdir = tmp_path / "out"

    result = clean_video(demo_mov, outdir, deep_clean=True)

    assert result.success, result.error
    assert result.method == "deep"
    assert result.output == outdir / f"{demo_mov.stem}_clean.mp4"
    assert result.verification is not None and result.verification.verified
    assert result.verification.stream_check == "sei_free"
    probe = ffprobe(result.output)
    video = primary_video_stream(probe)
    # Portrait video: ffmpeg physically rotates 1280x720 + -90 matrix into 720x1280.
    assert (video["width"], video["height"]) == (720, 1280)
    assert rotation_of(video) in (None, 0)
    assert video["codec_name"] == "h264"
    assert video["pix_fmt"] == "yuv420p10le"
    assert video["color_transfer"] == "arib-std-b67"
    assert video["color_primaries"] == "bt2020"
    assert video["color_space"] == "bt2020nc"
    assert _streams_by_type(probe, "audio")[0]["codec_name"] == "aac"
    assert abs(float(probe["format"]["duration"]) - source_duration) < 0.15
    assert _format_tag_keys(probe) <= ALLOWED_FORMAT_TAGS
    raw = result.output.read_bytes()
    assert canaries_present(raw, include=GENERIC_ENCODER_NEEDLES + [b"Core Media"]) == []
    assert result.output.stat().st_size > 500_000
    assert decode_ok(result.output)


def test_demo_mov_smart_convert_to_mp4(tmp_path: Path, demo_mov: Path) -> None:
    outdir = tmp_path / "out"
    result = convert_video(demo_mov, outdir, force_transcode=False)
    assert result.success, result.error
    assert result.method == "remux-audio"
    assert result.output == outdir / f"{demo_mov.stem}_converted.mp4"
    assert result.verification is not None and result.verification.verified
    assert result.verification.stream_check == "sei_free"
    probe = ffprobe(result.output)
    video = primary_video_stream(probe)
    assert video["codec_name"] == "h264"
    assert rotation_of(video) == -90
    assert _streams_by_type(probe, "audio")[0]["codec_name"] == "aac"
    assert _format_tag_keys(probe) <= ALLOWED_FORMAT_TAGS
    assert frame_hashes(demo_mov, "v:0") == frame_hashes(result.output, "v:0")
    assert decode_ok(result.output)


# ---------------------------------------------------------------------------
# Format matrix: lossless cleaning
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "suffix,vcodec,acodec,out_suffix,expected_method,out_v,out_a",
    [
        (".mov", "h264", "aac", ".mov", "lossless", "h264", "aac"),
        (".mkv", "h264", "aac", ".mp4", "deep-fallback", "h264", "aac"),
        (".webm", "vp9", "opus", ".mp4", "deep-fallback", "h264", "aac"),
        (".avi", "mpeg4", "mp3", ".mp4", "deep-fallback", "h264", "aac"),
        (".ogv", "theora", "vorbis", ".mp4", "deep-fallback", "h264", "aac"),
        (".flv", "h264", "aac", ".mp4", "deep-fallback", "h264", "aac"),
        (".ts", "h264", "aac", ".mp4", "deep-fallback", "h264", "aac"),
        (".wmv", "wmv2", "wmav2", ".mp4", "deep-fallback", "h264", "aac"),
    ],
)
def test_clean_supported_video_formats(
    tmp_path: Path,
    suffix: str,
    vcodec: str,
    acodec: str,
    out_suffix: str,
    expected_method: str,
    out_v: str,
    out_a: str,
) -> None:
    source = make_video(tmp_path / f"clip{suffix}", vcodec=vcodec, acodec=acodec, metadata=True)
    original_bytes = source.read_bytes()
    outdir = tmp_path / "out"

    if suffix != ".ts":
        found = inspect_video_metadata(source)
        assert found, f"Expected metadata to be detected in {suffix}"

    result = clean_video(source, outdir, deep_clean=False)

    assert result.success, result.error
    assert result.method == expected_method, (result.method, result.fallback_reason)
    assert result.output == outdir / f"clip_clean{out_suffix}"
    assert result.verification is not None and result.verification.verified
    assert source.read_bytes() == original_bytes
    assert temp_leftovers(outdir) == []
    probe = ffprobe(result.output)
    assert _streams_by_type(probe, "video")[0]["codec_name"] == out_v
    assert _streams_by_type(probe, "audio")[0]["codec_name"] == out_a
    assert _format_tag_keys(probe) <= ALLOWED_FORMAT_TAGS
    raw = result.output.read_bytes()
    assert canaries_present(raw) == []
    assert decode_ok(result.output)
    if suffix == ".mov":
        assert not result.fallback_reason
    else:
        # Lossless video is only offered for structurally audited MP4/MOV-family
        # H.264/HEVC video; everything else re-encodes to MP4. Audio is always
        # re-encoded to fresh AAC.
        assert result.fallback_reason and "MP4/MOV" in result.fallback_reason


# ---------------------------------------------------------------------------
# Smart conversion matrix
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "suffix,vcodec,acodec,expected_method,out_v,out_a,compare_video_frames",
    [
        (".mov", "h264", "aac", "remux-audio", "h264", "aac", True),
        (".mkv", "h264", "opus", "remux-audio", "h264", "aac", True),
        (".webm", "vp9", "opus", "transcode", "h264", "aac", False),
        (".avi", "mpeg4", "mp3", "transcode", "h264", "aac", False),
        (".ogv", "theora", "vorbis", "transcode", "h264", "aac", False),
        (".wmv", "wmv2", "wmav2", "transcode", "h264", "aac", False),
        (".flv", "h264", "aac", "remux-audio", "h264", "aac", True),
        (".mov", "hevc", "aac", "transcode-fallback", "h264", "aac", False),
        (".mov", "prores", "pcm_s16le", "transcode", "h264", "aac", False),
    ],
)
def test_convert_to_mp4_smart_modes(
    tmp_path: Path,
    suffix: str,
    vcodec: str,
    acodec: str,
    expected_method: str,
    out_v: str,
    out_a: str,
    compare_video_frames: bool,
) -> None:
    source = make_video(tmp_path / f"clip{suffix}", vcodec=vcodec, acodec=acodec, metadata=True)
    original_bytes = source.read_bytes()
    source_duration = float(ffprobe(source)["format"]["duration"])
    outdir = tmp_path / "out"

    result = convert_video(source, outdir, force_transcode=False)

    assert result.success, result.error
    assert result.method == expected_method, (result.method, result.fallback_reason)
    if expected_method.endswith("fallback"):
        # HEVC SEI in hvcC cannot be stripped safely, so verification forces transcode.
        assert result.fallback_reason and "SEI" in result.fallback_reason
    assert result.output == outdir / "clip_converted.mp4"
    assert result.verification is not None and result.verification.verified
    assert source.read_bytes() == original_bytes
    assert temp_leftovers(outdir) == []
    probe = ffprobe(result.output)
    assert probe["format"]["format_name"] == "mov,mp4,m4a,3gp,3g2,mj2"
    assert _streams_by_type(probe, "video")[0]["codec_name"] == out_v
    assert _streams_by_type(probe, "audio")[0]["codec_name"] == out_a
    assert not probe.get("chapters")
    assert _format_tag_keys(probe) <= ALLOWED_FORMAT_TAGS
    assert abs(float(probe["format"]["duration"]) - source_duration) < 0.25
    raw = result.output.read_bytes()
    assert canaries_present(raw) == []
    if compare_video_frames:
        assert frame_hashes(source, "v:0") == frame_hashes(result.output, "v:0")
    assert decode_ok(result.output)


def test_convert_full_mp4_smart_remux_strips_chapters_cover_and_data(tmp_path: Path) -> None:
    source = make_full_mp4(tmp_path / "full.mp4")
    outdir = tmp_path / "out"
    result = convert_video(source, outdir, force_transcode=False)
    assert result.success, result.error
    assert result.method == "remux-audio"
    assert result.verification is not None and result.verification.verified
    probe = ffprobe(result.output)
    assert [s["codec_type"] for s in probe["streams"]] == ["video", "audio"]
    assert not probe.get("chapters")
    assert _format_tag_keys(probe) <= ALLOWED_FORMAT_TAGS
    raw = result.output.read_bytes()
    assert canaries_present(raw, include=GENERIC_ENCODER_NEEDLES + [b"CanaryChapter"]) == []
    assert frame_hashes(source, "v:0") == frame_hashes(result.output, "v:0")
    assert decode_ok(result.output)


def test_convert_force_transcode_scrubs_codec_level_encoder_strings(tmp_path: Path) -> None:
    source = make_video(tmp_path / "clip.mov", vcodec="h264", acodec="aac", metadata=True)
    outdir = tmp_path / "out"
    result = convert_video(source, outdir, force_transcode=True)
    assert result.success, result.error
    assert result.method == "transcode"
    assert result.fallback_reason is None
    assert result.verification is not None and result.verification.verified
    assert result.verification.stream_check == "sei_free"
    probe = ffprobe(result.output)
    assert _streams_by_type(probe, "video")[0]["codec_name"] == "h264"
    assert _streams_by_type(probe, "audio")[0]["codec_name"] == "aac"
    assert _format_tag_keys(probe) <= ALLOWED_FORMAT_TAGS
    assert canaries_present(result.output.read_bytes(), include=GENERIC_ENCODER_NEEDLES) == []
    assert decode_ok(result.output)


def test_clean_falls_back_to_deep_if_lossless_remux_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = make_video(tmp_path / "clip.mp4", vcodec="h264", acodec="aac", metadata=True)

    def broken_remux(source_path, tmp_out, probe, out_ext):
        return ["-i", str(source_path), "-c", "copy", "-f", "definitely_not_a_muxer", str(tmp_out)]

    monkeypatch.setattr(video_ops, "_remux_args", broken_remux)
    outdir = tmp_path / "out"
    result = clean_video(source, outdir, deep_clean=False)
    assert result.success, result.error
    assert result.method == "deep-fallback"
    assert result.fallback_reason and "Lossless remux failed" in result.fallback_reason
    assert result.output == outdir / "clip_clean.mp4"
    assert result.verification is not None and result.verification.verified
    assert canaries_present(result.output.read_bytes(), include=GENERIC_ENCODER_NEEDLES) == []
    assert decode_ok(result.output)


def test_convert_falls_back_to_full_transcode_if_smart_attempt_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = make_video(tmp_path / "clip.mov", vcodec="h264", acodec="aac", metadata=True)

    def broken_smart(source_path, tmp_out, probe):
        return ["-i", str(source_path), "-c", "copy", "-f", "definitely_not_a_muxer", str(tmp_out)], "remux"

    monkeypatch.setattr(video_ops, "_smart_convert_args", broken_smart)
    result = convert_video(source, tmp_path / "out", force_transcode=False)
    assert result.success, result.error
    assert result.method == "transcode-fallback"
    assert result.fallback_reason
    assert result.verification is not None and result.verification.verified
    probe = ffprobe(result.output)
    assert _streams_by_type(probe, "video")[0]["codec_name"] == "h264"
    assert _streams_by_type(probe, "audio")[0]["codec_name"] == "aac"
    assert canaries_present(result.output.read_bytes(), include=GENERIC_ENCODER_NEEDLES) == []
    assert decode_ok(result.output)


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("action", [Action.CLEAN, Action.CONVERT])
def test_video_without_audio(tmp_path: Path, action: Action) -> None:
    source = make_video(tmp_path / "silent.mp4", vcodec="h264", acodec="aac", metadata=True, no_audio=True)
    result = process_file(source, action, output_dir=tmp_path / "out")
    assert result.success, result.error
    assert result.verification is not None and result.verification.verified
    probe = ffprobe(result.output)
    assert _streams_by_type(probe, "video")
    assert not _streams_by_type(probe, "audio")
    assert canaries_present(result.output.read_bytes()) == []
    assert decode_ok(result.output)


def test_multiple_audio_tracks_survive_clean_and_convert(tmp_path: Path) -> None:
    source = tmp_path / "multi_audio.mp4"
    ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=160x120:rate=24:duration=1",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:duration=1",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=880:duration=1",
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-map",
        "2:a:0",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-flags:v",
        "+bitexact",
        "-c:a",
        "aac",
        "-b:a",
        "96k",
        "-flags:a",
        "+bitexact",
        "-fflags",
        "+bitexact",
        "-metadata",
        "title=CanaryMultiAudio",
        "-metadata",
        "location=+12.3456-045.6789/",
        str(source),
    )
    outdir = tmp_path / "out"
    for label, kwargs in (("lossless", {"deep_clean": False}), ("deep", {"deep_clean": True})):
        result = clean_video(source, outdir, **kwargs)
        assert result.success, result.error
        assert result.verification is not None and result.verification.verified
        probe = ffprobe(result.output)
        assert len(_streams_by_type(probe, "audio")) == 2
        assert canaries_present(result.output.read_bytes()) == []
        assert decode_ok(result.output)
    converted = convert_video(source, outdir, force_transcode=False)
    assert converted.success, converted.error
    assert converted.method == "remux-audio"
    assert converted.verification is not None and converted.verification.verified
    assert len(_streams_by_type(ffprobe(converted.output), "audio")) == 2
    assert canaries_present(converted.output.read_bytes()) == []


def test_privacy_first_defaults_are_full_reencode(tmp_path: Path) -> None:
    source = make_video(tmp_path / "clip.mov", vcodec="h264", acodec="aac", metadata=True)

    cleaned = clean_video(source, tmp_path / "clean")
    assert cleaned.success, cleaned.error
    assert cleaned.method == "deep"
    assert cleaned.output.suffix == ".mp4"
    assert cleaned.verification is not None and cleaned.verification.verified
    assert cleaned.verification.checks["mp4_metadata_boxes_clean"] is True

    converted = convert_video(source, tmp_path / "convert")
    assert converted.success, converted.error
    assert converted.method == "transcode"
    assert converted.fallback_reason is None
    assert converted.verification is not None and converted.verification.verified
    assert converted.verification.checks["mp4_metadata_boxes_clean"] is True
    assert canaries_present(cleaned.output.read_bytes(), include=GENERIC_ENCODER_NEEDLES) == []
    assert canaries_present(converted.output.read_bytes(), include=GENERIC_ENCODER_NEEDLES) == []


def test_lossless_mp4_reencodes_audio_codec_that_cannot_be_audited(tmp_path: Path) -> None:
    # MP3 (LAME) audio is not structurally audited, so lossless video mode
    # keeps the H.264 bitstream but re-encodes audio to fresh AAC.
    source = make_video(tmp_path / "mp3_audio.mp4", vcodec="h264", acodec="mp3", metadata=True)
    result = clean_video(source, tmp_path / "out", deep_clean=False)
    assert result.success, result.error
    assert result.method == "lossless"
    assert result.fallback_reason is None
    assert result.output.suffix == ".mp4"
    assert result.verification is not None and result.verification.verified
    probe = ffprobe(result.output)
    assert _streams_by_type(probe, "video")[0]["codec_name"] == "h264"
    assert _streams_by_type(probe, "audio")[0]["codec_name"] == "aac"
    assert frame_hashes(source, "v:0") == frame_hashes(result.output, "v:0")


def test_random_marker_bytes_in_mdat_do_not_fail_verification(tmp_path: Path) -> None:
    # Regression for TW-003: no raw ASCII substring scan over compressed payloads.
    source = make_video(tmp_path / "clip.mp4", vcodec="h264", acodec="aac", metadata=True)
    clean = clean_video(source, tmp_path / "out", deep_clean=False)
    assert clean.success, clean.error
    assert clean.method == "lossless"
    data = bytearray(clean.output.read_bytes())
    mdat = data.find(b"mdat")
    assert mdat > 4
    box_start = mdat - 4
    box_size = int.from_bytes(data[box_start:box_start + 4], "big")
    inject_at = box_start + box_size - 16
    data[inject_at:inject_at + 9] = b"LAME\x00DivX"
    mutated = tmp_path / "random_marker_bytes.mp4"
    mutated.write_bytes(data)
    report = verify_video(mutated)
    assert report.verified, report.issues
    assert "codec_markers_removed" not in report.checks


def test_mp4_box_audit_flags_nonempty_metadata_boxes(tmp_path: Path) -> None:
    source = make_video(tmp_path / "clip.mp4", vcodec="h264", acodec="aac", metadata=True)
    clean = clean_video(source, tmp_path / "out", deep_clean=True)
    assert clean.success, clean.error
    assert video_ops._mp4_metadata_box_issues(clean.output) == []
    assert verify_video(clean.output).checks["mp4_metadata_boxes_clean"] is True

    dirty = tmp_path / "dirty_boxes.mp4"
    ffmpeg(
        "-i",
        clean.output,
        "-c",
        "copy",
        "-movflags",
        "+use_metadata_tags",
        "-metadata",
        "title=CanaryTitle",
        "-metadata",
        "com.apple.quicktime.make=CanaryMake",
        str(dirty),
    )
    issues = video_ops._mp4_metadata_box_issues(dirty)
    assert issues
    assert any(("ilst" in issue or "metadata" in issue or "meta box" in issue) for issue in issues)
    assert not verify_video(dirty).verified


def test_mov_apple_device_and_camera_metadata_is_fully_removed(tmp_path: Path) -> None:
    source = make_video(
        tmp_path / "device.mov",
        vcodec="h264",
        acodec="aac",
        metadata=True,
        extra_out=[
            "-movflags",
            "+use_metadata_tags",
            "-metadata",
            "com.apple.quicktime.software=CanarySoftware",
            "-metadata",
            "com.apple.quicktime.camera.lens.model=CanaryLensModel",
            "-metadata",
            "com.apple.quicktime.camera.iso=CanaryISO",
            "-metadata",
            "com.apple.quicktime.camera.focal.length=CanaryFocal",
            "-metadata",
            "com.apple.quicktime.location.ISO6709=+12.3456-045.6789/",
            "-metadata",
            "com.apple.quicktime.make=CanaryAppleMake",
            "-metadata",
            "com.apple.quicktime.model=CanaryAppleModel",
            "-metadata",
            "com.apple.quicktime.creationdate=2024-01-02T03:04:05+0100",
            "-metadata",
            "com.apple.quicktime.camera.lens.serial=CanaryLensSerial",
        ],
    )
    source_raw = source.read_bytes()
    for needle in (b"CanarySoftware", b"CanaryLensModel", b"CanaryISO", b"ISO6709", b"CanaryAppleMake", b"CanaryLensSerial"):
        assert needle in source_raw
    found = inspect_video_metadata(source)
    assert any("GPS" in name for name in found)
    assert any("Camera" in name for name in found)
    assert any("Software/device" in name for name in found)
    assert not verify_video(source).verified

    outdir = tmp_path / "out"
    for deep, label in ((False, "lossless"), (True, "deep")):
        result = clean_video(source, outdir, deep_clean=deep)
        assert result.success, result.error
        assert result.verification is not None and result.verification.verified
        assert result.verification.checks["mp4_metadata_boxes_clean"] is True
        raw = result.output.read_bytes()
        assert canaries_present(raw, include=[b"com.apple.quicktime", b"ISO6709", b"CanaryLensSerial"]) == []
        probe = ffprobe(result.output)
        assert _format_tag_keys(probe) <= ALLOWED_FORMAT_TAGS


def test_mxf_lossless_attempt_falls_back_to_clean_mp4(tmp_path: Path) -> None:
    source = tmp_path / "clip.mxf"
    ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=160x120:rate=24:duration=1",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:sample_rate=48000:duration=1",
        "-c:v",
        "mpeg2video",
        "-q:v",
        "5",
        "-c:a",
        "pcm_s16le",
        "-metadata",
        "title=CanaryTitle",
        str(source),
    )
    result = clean_video(source, tmp_path / "out", deep_clean=False)
    assert result.success, result.error
    assert result.method == "deep-fallback"
    assert result.output.suffix == ".mp4"
    assert result.fallback_reason and "MP4/MOV" in result.fallback_reason
    assert result.verification is not None and result.verification.verified
    assert result.verification.checks["mp4_metadata_boxes_clean"] is True
    assert canaries_present(result.output.read_bytes()) == []
    assert decode_ok(result.output)


def test_convert_skips_images(tmp_path: Path) -> None:
    from media_factory import save_png

    source = save_png(tmp_path / "photo.png")
    result = process_file(source, Action.CONVERT, output_dir=tmp_path / "out")
    assert result.skipped
    assert not result.success
    assert result.output is None
    assert "image" in result.message.lower()
    assert not (tmp_path / "out").exists() or list((tmp_path / "out").iterdir()) == []


def test_corrupt_video_fails_cleanly(tmp_path: Path) -> None:
    source = tmp_path / "broken.mp4"
    source.write_bytes(b"not a real mp4 file")
    outdir = tmp_path / "out"
    for action in (Action.CLEAN, Action.CONVERT):
        result = process_file(source, action, output_dir=outdir)
        assert not result.success
        assert result.output is None
        assert result.error
        assert source.read_bytes() == b"not a real mp4 file"
    assert not outdir.exists() or list(outdir.iterdir()) == []


def test_missing_video_reports_error(tmp_path: Path) -> None:
    result = clean_video(tmp_path / "missing.mp4", tmp_path / "out")
    assert not result.success
    assert "does not exist" in (result.error or "")


def test_pre_canceled_video_does_nothing(tmp_path: Path) -> None:
    source = make_video(tmp_path / "clip.mp4", vcodec="h264", acodec="aac")
    cancel = threading.Event()
    cancel.set()
    outdir = tmp_path / "out"
    result = clean_video(source, outdir, cancel_event=cancel)
    assert result.canceled
    assert result.output is None
    assert not outdir.exists() or list(outdir.iterdir()) == []


def test_video_collision_naming(tmp_path: Path) -> None:
    source = make_video(tmp_path / "clip.mp4", vcodec="h264", acodec="aac")
    outdir = tmp_path / "out"
    first = clean_video(source, outdir)
    second = clean_video(source, outdir)
    assert first.success and second.success
    assert first.output.name == "clip_clean.mp4"
    assert second.output.name == "clip_clean_2.mp4"
    assert first.output.stat().st_size > 0
    assert second.output.stat().st_size > 0


def test_verify_video_honors_cancel_event(tmp_path: Path) -> None:
    source = make_full_mp4(tmp_path / "full.mp4")
    cancel = threading.Event()
    cancel.set()
    report = verify_video(source, cancel_event=cancel)
    assert not report.verified
    assert report.issues == ["Cancelled."]


def test_verify_video_accepts_clean_output_and_rejects_dirty(tmp_path: Path) -> None:
    source = make_full_mp4(tmp_path / "full.mp4")
    assert not verify_video(source).verified
    result = clean_video(source, tmp_path / "out")
    assert result.success
    report = verify_video(result.output)
    assert report.verified
    assert report.issues == []
    assert report.checks["container_tags_removed"]
    assert report.checks["stream_tags_removed"]
    assert report.checks["chapters_removed"]
    assert report.checks["only_primary_video_and_audio"]
    assert report.checks["mp4_metadata_boxes_clean"]
    assert report.checks["audio_reencoded_to_aac"]


def test_lossless_mode_actually_reencodes_audio_packets(tmp_path: Path) -> None:
    source = make_video(tmp_path / "clip.mp4", vcodec="h264", acodec="aac", metadata=True)
    result = clean_video(source, tmp_path / "out", deep_clean=False)
    assert result.success, result.error
    assert result.method == "lossless"

    def packet_hash(path: Path) -> str:
        proc = subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-i", str(path),
                "-map", "0:a:0", "-c", "copy", "-f", "adts", "-",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
        return hashlib.sha256(proc.stdout).hexdigest()

    assert packet_hash(source) != packet_hash(result.output)
    assert frame_hashes(source, "v:0") == frame_hashes(result.output, "v:0")


def test_verify_video_rejects_audio_codec_not_reencoded_to_aac(tmp_path: Path) -> None:
    source = make_video(tmp_path / "clip.mp4", vcodec="h264", acodec="ac3", metadata=False)
    report = verify_video(source)
    assert not report.verified
    assert report.checks["audio_reencoded_to_aac"] is False
    assert any("Audio codec" in issue for issue in report.issues)


def _mp4_box(typ: bytes, payload: bytes) -> bytes:
    return (8 + len(payload)).to_bytes(4, "big") + typ + payload


def test_mp4_box_audit_fails_closed_on_custom_top_level_box(tmp_path: Path) -> None:
    source = make_video(tmp_path / "clip.mp4", vcodec="h264", acodec="aac", metadata=False)
    clean = clean_video(source, tmp_path / "out", deep_clean=True)
    assert clean.success, clean.error
    data = clean.output.read_bytes()
    custom = tmp_path / "custom_box.mp4"
    custom.write_bytes(data + _mp4_box(b"abcd", b"PRIVATE-DATA"))
    issues = video_ops._mp4_metadata_box_issues(custom)
    assert any("Unexpected top-level MP4 box: abcd" in issue for issue in issues)
    report = verify_video(custom)
    assert not report.verified


def test_mp4_box_audit_fails_closed_on_malformed_or_truncated_boxes(tmp_path: Path) -> None:
    source = make_video(tmp_path / "clip.mp4", vcodec="h264", acodec="aac", metadata=False)
    clean = clean_video(source, tmp_path / "out", deep_clean=True)
    assert clean.success, clean.error
    data = bytearray(clean.output.read_bytes())

    malformed = bytearray(data)
    moov = malformed.find(b"moov") - 4
    assert moov >= 0
    malformed[moov + 8 : moov + 12] = (0x7FFFFFFF).to_bytes(4, "big")
    bad_child = tmp_path / "bad_child.mp4"
    bad_child.write_bytes(malformed)
    issues = video_ops._mp4_metadata_box_issues(bad_child)
    assert any("Malformed/truncated MP4 box in moov" in issue for issue in issues)
    assert not verify_video(bad_child).verified

    truncated = tmp_path / "truncated.mp4"
    truncated.write_bytes(bytes(data) + b"\x00\x00\x00")
    issues = video_ops._mp4_metadata_box_issues(truncated)
    assert any("truncated top-level box header" in issue for issue in issues)
    assert not verify_video(truncated).verified


def test_mp4_box_audit_recurses_into_fragmented_moof(tmp_path: Path) -> None:
    source = make_video(tmp_path / "clip.mp4", vcodec="h264", acodec="aac", metadata=False)
    clean = clean_video(source, tmp_path / "out", deep_clean=True)
    assert clean.success, clean.error
    base = clean.output.read_bytes()

    clean_moof = _mp4_box(
        b"moof",
        _mp4_box(b"mfhd", b"\x00" * 8) + _mp4_box(b"traf", _mp4_box(b"tfhd", b"\x00" * 8)),
    )
    clean_frag = tmp_path / "frag_clean.mp4"
    clean_frag.write_bytes(base + clean_moof)
    assert video_ops._mp4_metadata_box_issues(clean_frag) == []

    dirty_moof = _mp4_box(
        b"moof",
        _mp4_box(b"mfhd", b"\x00" * 8)
        + _mp4_box(
            b"traf",
            _mp4_box(b"tfhd", b"\x00" * 8) + _mp4_box(b"uuid", b"PRIVATE-METADATA"),
        ),
    )
    dirty_frag = tmp_path / "frag_dirty.mp4"
    dirty_frag.write_bytes(base + dirty_moof)
    issues = video_ops._mp4_metadata_box_issues(dirty_frag)
    assert any("MP4 uuid box: moof/traf/uuid" in issue for issue in issues)


def test_ffmpeg_processing_timeout_is_configurable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRACEWIPER_FFMPEG_TIMEOUT", "0.5")
    assert video_ops._processing_timeout(tmp_path / "clip.mp4") == 0.5
    monkeypatch.delenv("TRACEWIPER_FFMPEG_TIMEOUT")
    assert video_ops._processing_timeout(tmp_path / "clip.mp4") > 0


def test_run_process_timeout_kills_process_group(tmp_path: Path) -> None:
    from tracewiper.core.tools import run_process

    pid_file = tmp_path / "child.pid"
    started = time.monotonic()
    rc, stderr, canceled = run_process(
        ["/bin/sh", "-c", f"sleep 30 & echo $! > {pid_file}; wait"],
        timeout=0.5,
    )
    elapsed = time.monotonic() - started
    assert rc == 124
    assert canceled is False
    assert "Timed out" in stderr
    assert elapsed < 5
    pid = int(pid_file.read_text().strip())
    deadline = time.monotonic() + 3
    while os.path.exists(f"/proc/{pid}") and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not os.path.exists(f"/proc/{pid}")


def test_verify_video_xattr_error_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = make_video(tmp_path / "clip.mp4", vcodec="h264", acodec="aac", metadata=False)
    clean = clean_video(source, tmp_path / "out", deep_clean=True)
    assert clean.success, clean.error

    def broken_listxattr(path):
        raise OSError("xattr read denied")

    monkeypatch.setattr("tracewiper.core.tools.os.listxattr", broken_listxattr)
    report = verify_video(clean.output)
    assert not report.verified
    assert report.checks["xattrs_clean"] == "inconclusive"
    assert any("xattr" in issue.lower() for issue in report.issues)


def test_video_empty_summary_only_claims_ffprobe_visibility() -> None:
    assert video_ops._removed_summary([]) == "No FFprobe-visible container/stream metadata found; file rewritten clean."


def test_video_input_budget_and_probe_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tracewiper.core import video_ops

    source = make_video(tmp_path / "clip.mp4", vcodec="h264", acodec="aac", metadata=False)
    monkeypatch.setattr(video_ops, "MAX_VIDEO_INPUT_BYTES", 1024)
    result = clean_video(source, tmp_path / "out", deep_clean=False)
    assert not result.success
    assert "too large" in (result.error or "").lower()


def test_terminator_nal_types_are_allowed_and_not_stripped() -> None:
    import sys

    from tracewiper.core import video_ops

    assert {10, 11} <= video_ops.H264_ALLOWED_NAL_TYPES
    assert {36, 37} <= video_ops.HEVC_ALLOWED_NAL_TYPES

    def removed_types(codec: str) -> set[int]:
        args = video_ops._stream_copy_video_args(codec)
        bsf = args[-1]
        return {int(part) for part in bsf.split("remove_types=", 1)[1].split("|") if part}

    assert not ({10, 11} & removed_types("h264"))
    assert not ({36, 37} & removed_types("hevc"))

    h264_ok = (
        "import sys; sys.stdout.buffer.write("
        "b'\\x00\\x00\\x01\\x0a\\x80\\x00\\x00\\x01\\x0b\\x80')"
    )
    hevc_ok = (
        "import sys; sys.stdout.buffer.write("
        "b'\\x00\\x00\\x01\\x48\\x01\\x00\\x00\\x01\\x4a\\x01')"
    )
    h264_bad = "import sys; sys.stdout.buffer.write(b'\\x00\\x00\\x01\\x06\\x80')"
    assert video_ops._scan_annexb_stream([sys.executable, "-c", h264_ok], "h264") is False
    assert video_ops._scan_annexb_stream([sys.executable, "-c", hevc_ok], "hevc") is False
    assert video_ops._scan_annexb_stream([sys.executable, "-c", h264_bad], "h264") is True


def test_run_attempt_refuses_symlink_temp_output(tmp_path: Path) -> None:
    from tracewiper.core import video_ops

    target = tmp_path / "target.txt"
    target.write_text("safe")
    link = tmp_path / "output.mp4"
    link.symlink_to(target)
    ok, canceled, error = video_ops._run_attempt(["-version", str(link)], link, None)
    assert not ok and not canceled
    assert "safely" in error
    assert target.read_text() == "safe"


def test_deep_transcode_args_bounds_x264_threads_for_4k() -> None:
    from pathlib import Path

    probe = {
        "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2"},
        "streams": [
            {
                "codec_type": "video",
                "codec_name": "h264",
                "width": 3840,
                "height": 2160,
                "pix_fmt": "yuv420p",
            }
        ],
    }
    args = video_ops._deep_transcode_args(Path("in.mov"), Path("out.mp4"), probe)
    assert "-threads" in args
    threads = int(args[args.index("-threads") + 1])
    assert 1 <= threads <= 8


def test_missing_decoder_detail_is_surfaced() -> None:
    stderr = (
        "[aist#0:1/apple_apac @ 0x1] Decoding requested, but no decoder found for: apple_apac\n"
        "Error opening output file /tmp/x.mp4.\n"
        "Error opening output files: Invalid argument\n"
    )
    detail = video_ops._error_detail(stderr)
    assert "no decoder found for: apple_apac" in detail
    assert video_ops._missing_decoder_codecs(detail) == {"apple_apac"}


def _make_two_audio_source(tmp_path: Path) -> Path:
    source = tmp_path / "two_audio.mov"
    ffmpeg(
        "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=24:duration=1",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
        "-f", "lavfi", "-i", "sine=frequency=880:duration=1",
        "-map", "0:v:0", "-map", "1:a:0", "-map", "2:a:0",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "64k",
        "-metadata", "title=CanaryTitle",
        str(source),
    )
    return source


def _install_fake_apac_probe(monkeypatch: pytest.MonkeyPatch, source: Path) -> None:
    real_probe = ffprobe(source)
    fake_probe = __import__("copy").deepcopy(real_probe)
    audio_streams = [s for s in fake_probe.get("streams", []) if s.get("codec_type") == "audio"]
    assert len(audio_streams) == 2
    audio_streams[1]["codec_name"] = "apple_apac"
    original = video_ops.run_ffprobe_json

    def wrapped(path, **kwargs):
        if Path(path) == source:
            return fake_probe
        return original(path, **kwargs)

    monkeypatch.setattr(video_ops, "run_ffprobe_json", wrapped)


def _flaky_missing_decoder(monkeypatch: pytest.MonkeyPatch) -> dict[str, bool]:
    state = {"failed": False}
    original = video_ops._run_attempt

    def flaky(args, tmp_path, cancel_event, **kwargs):
        if not state["failed"] and "0:a:1?" in args:
            state["failed"] = True
            return False, False, "[aist#0:1/apple_apac] Decoding requested, but no decoder found for: apple_apac"
        return original(args, tmp_path, cancel_event, **kwargs)

    monkeypatch.setattr(video_ops, "_run_attempt", flaky)
    return state


@pytest.mark.parametrize("deep", [True, False])
def test_clean_skips_undecodable_audio_track_and_reports_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deep: bool
) -> None:
    source = _make_two_audio_source(tmp_path)
    _install_fake_apac_probe(monkeypatch, source)
    state = _flaky_missing_decoder(monkeypatch)
    result = clean_video(source, tmp_path / "out", deep_clean=deep)
    assert result.success, result.error
    assert result.method == ("deep" if deep else "lossless")
    assert state["failed"] is True
    assert "apple_apac" in result.message
    assert "Skipped 1 audio track" in result.message
    assert any("Unsupported audio track (apple_apac)" in item for item in result.removed)
    assert result.verification is not None and result.verification.verified
    probe = ffprobe(result.output)
    assert [s.get("codec_name") for s in _streams_by_type(probe, "audio")] == ["aac"]
    assert [s.get("codec_name") for s in _streams_by_type(probe, "video")] == ["h264"]


@pytest.mark.parametrize("force", [True, False])
def test_convert_skips_undecodable_audio_track_and_reports_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, force: bool
) -> None:
    source = _make_two_audio_source(tmp_path)
    _install_fake_apac_probe(monkeypatch, source)
    state = _flaky_missing_decoder(monkeypatch)
    result = convert_video(source, tmp_path / "out", force_transcode=force)
    assert result.success, result.error
    assert result.method == ("transcode" if force else "remux-audio")
    assert state["failed"] is True
    assert "apple_apac" in result.message
    assert "Skipped 1 audio track" in result.message
    assert result.verification is not None and result.verification.verified
    probe = ffprobe(result.output)
    assert [s.get("codec_name") for s in _streams_by_type(probe, "audio")] == ["aac"]
