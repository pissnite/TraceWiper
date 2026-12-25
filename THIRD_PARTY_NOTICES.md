# Third-party notices and written offer

TraceWiper's own source is licensed under **MITNC-1.1** (see `LICENSE`). That
license does not replace or alter the licenses of the third-party components
below. The AppImage is an aggregate that includes separate third-party programs
and libraries; each remains under its own license.

## Bundled in the AppImage

- **FFmpeg / FFprobe n9.1-60-g6e8d120833** (`ffmpeg`, `ffprobe`, `libav*.so*`) —
  shared-library GPLv3 build from FFmpeg-Builds
  (`autobuild-2026-12-25-12-42`, `ffmpeg-n9.1-60-g6e8d120833-linux64-gpl-shared-9.1.tar.xz`).
  The build is from the FFmpeg release/9.1 branch at commit
  `6e8d12083321657c87c12cb0312bc865005d3683` (built 2026-12-25). FFmpeg is
  invoked as a separate process for probing, remuxing, transcoding and SEI
  removal. GPLv3 text: `licenses/GPLv3.txt`; build readme: `licenses/readme.txt`.
- **libjpeg-turbo / jpegtran 2.1.5-2** — IJG and BSD-style licenses; used for
  lossless JPEG rotation. The bundled binaries are Debian bookworm's
  `libjpeg-turbo-progs` / `libjpeg62-turbo` packages (max `GLIBC_2.34`).
  Source: https://github.com/libjpeg-turbo/libjpeg-turbo. Copyright/license
  text: `licenses/libjpeg-turbo-copyright.txt`.
- **Qt 6 / PySide6 6.12.1** — LGPLv3; GUI toolkit. Source:
  https://www.qt.io/ . LGPLv3 text: `licenses/LGPL-3.0.txt`.
- **Pillow 13.0.0** — MIT-CMU license; image decoding/re-encoding.
- **pillow-heif 1.9.0 / libheif / libde265 / libx265** — BSD-3-Clause /
  LGPLv3 / GPLv3 components used for HEIC/HEIF decoding and encoding.
- **rawpy 0.28.0 / LibRaw** — MIT / LGPLv2.1 / CDDL components used for
  DNG/camera RAW decoding. Source: https://github.com/letmaik/rawpy and
  https://www.libraw.org/
- **NumPy 2.5.5** — BSD-3-Clause; required by rawpy and tifffile.
- **tifffile 2026.12.12** — BSD-3-Clause; used for DNG/TIFF tag inspection.
- **FFmpeg build provider readme** — `licenses/readme.txt`.

## Build/test tools (not required to run the AppImage)

- **pytest** (MIT), **pytest-qt** (MIT), **PyInstaller** (GPLv2 with bootloader
  exception), **appimagetool 1.9.1** (MIT), **python-build-standalone**
  (PSF-2.0), and the Debian `libjpeg-turbo` packages.

## Written offer for corresponding source

For at least three years from the date of a release, the distributor of the
TraceWiper AppImage will provide, on request, the corresponding source code for
the GPLv3/LGPLv3 components included in that release, at no more than the cost
of physically performing the distribution. The exact FFmpeg source archive
for the bundled 9.1-branch build is also attached to the release as
`ffmpeg-n9.1-60-g6e8d120833.tar.gz` (SHA-256
`0f3628e8c598be73b22d0f0d84ad548647f0a30e56d46ece072087363db9db2d`).
Requests can be made through the repository issue tracker:
https://github.com/pissnite/TraceWiper/issues

Upstream sources:

- FFmpeg build: https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/tag/autobuild-2026-12-25-12-42
- FFmpeg corresponding source commit:
  https://github.com/FFmpeg/FFmpeg/commit/6e8d12083321657c87c12cb0312bc865005d3683
- Qt/PySide6: https://www.qt.io/download-open-source
- libjpeg-turbo: https://github.com/libjpeg-turbo/libjpeg-turbo
- libheif: https://github.com/strukturag/libheif
- LibRaw: https://www.libraw.org/download
- Pillow: https://github.com/python-pillow/Pillow
- rawpy: https://github.com/letmaik/rawpy
- NumPy: https://github.com/numpy/numpy
- tifffile: https://github.com/cgohlke/tifffile

Nothing in this notice is legal advice. The MITNC-1.1 license's restrictions
apply only to the extent permitted by applicable law and do not add restrictions
to third-party components beyond their own licenses.
