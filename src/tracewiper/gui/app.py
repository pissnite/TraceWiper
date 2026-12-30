"""Application entry point for TraceWiper."""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

from PySide6.QtCore import QTimer
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication

from .. import APP_ID, APP_NAME, __version__
from ..core.tools import env_value
from .main_window import MainWindow
from .resources import resource_path
from .theme import apply_theme


def _run_self_test(extra_paths: list[str]) -> int:
    """Headless packaging diagnostic (used to validate the AppImage bundle)."""
    from PIL import Image, PngImagePlugin

    from ..core import clean_image, clean_video, compare_metadata, convert_video, inspect_metadata
    from ..core.tools import DEFAULT_PROTOCOL_WHITELIST, ffmpeg_path, ffprobe_path, run_ffmpeg

    print(f"{APP_NAME} {__version__} self-test")
    try:
        print("ffmpeg:", ffmpeg_path())
        print("ffprobe:", ffprobe_path())
    except Exception as exc:
        print("TOOL ERROR:", exc)
        return 1
    if DEFAULT_PROTOCOL_WHITELIST != "file,crypto,data":
        print("SELF-TEST FAILED: production protocol whitelist changed:", DEFAULT_PROTOCOL_WHITELIST)
        return 1
    print("production protocol whitelist: file,crypto,data")
    try:
        import numpy
        import rawpy
        import tifffile

        print(
            f"raw support: rawpy {rawpy.__version__} / LibRaw {rawpy.libraw_version} / "
            f"numpy {numpy.__version__} / tifffile {tifffile.__version__}"
        )
    except Exception as exc:
        print("RAW SELF-TEST FAILED:", exc)
        return 1

    with tempfile.TemporaryDirectory(prefix="tracewiper-selftest-") as temp:
        work = Path(temp)
        # PNG text metadata
        png = Image.new("RGB", (64, 64), (20, 120, 200))
        png_meta = PngImagePlugin.PngInfo()
        png_meta.add_text("Author", "SelfTestCanaryPNG")
        png_path = work / "probe.png"
        png.save(png_path, pnginfo=png_meta)
        result = clean_image(png_path, work / "out")
        if not result.success or result.output is None:
            print("PNG SELF-TEST FAILED:", result.error)
            return 1
        if b"SelfTestCanaryPNG" in result.output.read_bytes():
            print("PNG SELF-TEST FAILED: canary survived")
            return 1
        report = inspect_metadata(png_path)
        if report.error or not any("SelfTestCanaryPNG" in f.value for f in report.fields):
            print("METADATA INSPECTOR SELF-TEST FAILED: PNG source not inspected", report.error)
            return 1
        comparison = compare_metadata(png_path, result.output)
        if comparison.error or comparison.removed_count == 0 or comparison.remaining_count != 0 or comparison.after_count != 0:
            print("METADATA INSPECTOR SELF-TEST FAILED: PNG diff", comparison.error)
            return 1
        print("image clean (PNG lossless): OK")

        # JPEG with EXIF canary
        jpg = Image.new("RGB", (64, 64), (200, 80, 40))
        exif = Image.Exif()
        exif[0x010F] = "SelfTestCanaryMake"
        exif[0x0110] = "SelfTestCanaryModel"
        exif[0x0131] = "SelfTestCanarySoftware"
        exif[0xA430] = "SelfTestCanaryOwner"
        exif[0xA431] = "SelfTestCanarySerial"
        exif[0x8825] = {
            1: "N",
            2: (12.0, 34.0, 56.0),
            3: "E",
            4: (45.0, 6.0, 7.0),
        }
        jpg_path = work / "probe.jpg"
        jpg.save(jpg_path, quality=90, exif=exif.tobytes(), comment=b"SelfTestCanaryComment")
        report = inspect_metadata(jpg_path)
        if report.error or not report.gps or report.get("exif:BodySerialNumber") is None:
            print("METADATA INSPECTOR SELF-TEST FAILED: JPEG source not inspected", report.error)
            return 1
        result = clean_image(jpg_path, work / "out")
        if not result.success or result.output is None:
            print("JPEG SELF-TEST FAILED:", result.error)
            return 1
        raw = result.output.read_bytes()
        if b"SelfTestCanary" in raw or b"Exif" in raw:
            print("JPEG SELF-TEST FAILED: canary survived")
            return 1
        comparison = compare_metadata(jpg_path, result.output)
        if comparison.error or not comparison.removed_count or comparison.remaining_count != 0 or comparison.after_count != 0:
            print("METADATA INSPECTOR SELF-TEST FAILED: JPEG diff", comparison.error)
            return 1
        print("image clean (JPEG lossless): OK")

        # Lossless rotation requires the bundled jpegtran + libjpeg.so.8.
        rot = Image.new("RGB", (128, 96), (30, 100, 200))
        rot_exif = Image.Exif()
        rot_exif[0x0112] = 6
        rot_path = work / "probe_rot.jpg"
        rot.save(rot_path, quality=92, exif=rot_exif.tobytes())
        result = clean_image(rot_path, work / "out")
        if not result.success or result.method != "lossless-rotate":
            print("JPEG ROTATION SELF-TEST FAILED:", result.error or result.method)
            return 1
        with Image.open(result.output) as rotated:
            if rotated.size != (96, 128):
                print("JPEG ROTATION SELF-TEST FAILED: wrong dimensions", rotated.size)
                return 1
        print("image clean (JPEG lossless rotation): OK")

        # AVIF + HEIC bundles (Pillow / pillow-heif native libraries)
        try:
            avif_path = work / "probe.avif"
            jpg.save(avif_path, format="AVIF", quality=80, exif=exif.tobytes())
            result = clean_image(avif_path, work / "out")
            if not result.success or result.output is None or b"SelfTestCanary" in result.output.read_bytes():
                print("AVIF SELF-TEST FAILED:", result.error or "canary survived")
                return 1
            print("image clean (AVIF re-encode): OK")
        except Exception as exc:
            print("AVIF SELF-TEST FAILED:", exc)
            return 1
        try:
            from pillow_heif import register_heif_opener

            register_heif_opener()
            heic_path = work / "probe.heic"
            jpg.save(heic_path, format="HEIF", quality=80, exif=exif.tobytes())
            result = clean_image(heic_path, work / "out")
            if not result.success or result.output is None or b"SelfTestCanary" in result.output.read_bytes():
                print("HEIC SELF-TEST FAILED:", result.error or "canary survived")
                return 1
            print("image clean (HEIC re-encode): OK")
        except Exception as exc:
            print("HEIC SELF-TEST FAILED:", exc)
            return 1

        video_paths: list[Path] = []
        if extra_paths:
            for raw_path in extra_paths:
                path = Path(raw_path)
                if not path.is_file():
                    print("SELF-TEST FAILED: file not found:", path)
                    return 1
                video_paths.append(path)
        else:
            # Always execute the bundled ffmpeg/ffprobe so release self-tests
            # exercise the real video pipeline even without a demo clip.
            # lavfi is only for synthesizing this probe clip; every cleaning and
            # conversion step below uses the strict production default whitelist.
            probe_video = work / "probe_selftest.mp4"
            rc, err, canceled = run_ffmpeg(
                [
                    "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=24:duration=0.5",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=0.5",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "64k",
                    "-metadata", "title=SelfTestCanaryTitle",
                    "-metadata", "artist=SelfTestCanaryArtist",
                    "-metadata", "location=+12.3456-045.6789/",
                    "-metadata", "make=SelfTestCanaryMake",
                    str(probe_video),
                ],
                timeout=60,
                protocol_whitelist="file,crypto,data,lavfi",
            )
            if canceled or rc != 0 or not probe_video.is_file():
                print("VIDEO SELF-TEST FAILED: could not generate probe clip:", err)
                return 1
            # Explicitly exercise a real file input under the strict default
            # whitelist (no lavfi override) before the full pipeline tests.
            rc, err, canceled = run_ffmpeg(
                ["-i", str(probe_video), "-f", "null", "-"],
                timeout=30,
            )
            if canceled or rc != 0:
                print("VIDEO SELF-TEST FAILED: strict file whitelist probe:", err)
                return 1
            print("video file probe (strict protocol whitelist): OK")
            video_paths.append(probe_video)

        for path in video_paths:
            report = inspect_metadata(path)
            if report.error:
                print("METADATA INSPECTOR SELF-TEST FAILED: video source not inspected", report.error)
                return 1
            if not extra_paths and (not report.gps or report.get("video:format:title") is None):
                print("METADATA INSPECTOR SELF-TEST FAILED: video tags/GPS not found")
                return 1
            for deep, label in ((False, "lossless"), (True, "deep")):
                result = clean_video(path, work / f"video-{label}", deep_clean=deep)
                if not result.success or result.output is None:
                    print(f"VIDEO SELF-TEST FAILED ({label}):", result.error)
                    return 1
                comparison = compare_metadata(path, result.output)
                if comparison.error or comparison.after_count != 0 or comparison.remaining_count != 0:
                    print(f"METADATA INSPECTOR SELF-TEST FAILED: video {label} diff", comparison.error)
                    return 1
                print(f"video clean ({label}): OK -> {result.output.name} [{result.method_label}]")
            result = convert_video(path, work / "video-convert")
            if not result.success or result.output is None:
                print("VIDEO CONVERT SELF-TEST FAILED:", result.error)
                return 1
            comparison = compare_metadata(path, result.output)
            if comparison.error or comparison.after_count != 0 or comparison.remaining_count != 0:
                print("METADATA INSPECTOR SELF-TEST FAILED: video convert diff", comparison.error)
                return 1
            print(f"video convert (MP4): OK -> {result.output.name} [{result.method_label}]")
        print("metadata inspector (before/after diff): OK")

    if "PIL.ImageMath" in sys.modules:
        print("SELFTEST FAILED: PIL.ImageMath was imported (CVE-2026-137940 surface)")
        return 1
    print("PIL.ImageMath is not imported: OK")
    print("SELFTEST OK")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv if argv is None else argv)
    if "--self-test" in args:
        extras = [arg for arg in args[1:] if not arg.startswith("-")]
        return _run_self_test(extras)
    if "--version" in args:
        print(f"{APP_NAME} {__version__}")
        return 0

    # Evaluate the environment override before the CLI short-circuit so that
    # --smoke-test also exercises the env_value import path used on normal launch.
    env_smoke_test = env_value("TRACEWIPER_SMOKE_TEST") == "1"
    smoke_test = "--smoke-test" in args or env_smoke_test
    file_args = [arg for arg in args[1:] if not arg.startswith("-")]

    QApplication.setApplicationName(APP_NAME)
    QApplication.setApplicationDisplayName(APP_NAME)
    QApplication.setApplicationVersion(__version__)
    QApplication.setOrganizationName(APP_NAME)
    QApplication.setDesktopFileName(APP_ID)

    app = QApplication([args[0] if args else APP_NAME])
    app.setWindowIcon(QIcon(str(resource_path("tracewiper-512.png"))))
    apply_theme(app)

    window = MainWindow(initial_paths=file_args)
    window.show()
    if smoke_test:
        QTimer.singleShot(600, app.quit)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
