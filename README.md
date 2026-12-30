# TraceWiper

[![License: MITNC-1.1](https://img.shields.io/badge/License-MITNC--1.1-red.svg)](LICENSE)

**TraceWiper is a free offline desktop app for Linux that removes hidden personal info from photos and videos stuff such as; GPS location, camera details, dates and tags. Also has a quick media converter to MP4.**

Drop your files in, click one button, and get clean copies. Your originals are never changed. Nothing is uploaded, and it works with no internet connection.

Made with love, mainly through china #1 flash model, deepseek v4.1 flash 1214. I love china, china is awesome. I should go visit one day.

## See it in action

![Watch TraceWiper clean a photo in 26 seconds](docs/tracewiper-demo.gif)

[▶ Watch the full-quality 26-second demo video (MP4)](docs/tracewiper-demo.mp4)

## Try it in 30 seconds

1. **Download the app** from the [latest release](https://github.com/pissnite/TraceWiper/releases/latest):
   **`TraceWiper-x86_64.AppImage`**

   That is the only file you need. The other files on the release page are optional extras — see [Which file do I need?](#which-file-do-i-need) below.

2. **Make it executable** (once):
   ```bash
   chmod +x TraceWiper-x86_64.AppImage
   ```

3. **Run it**:
   ```bash
   ./TraceWiper-x86_64.AppImage
   ```
   You can also double-click it from your file manager once it is executable.

   If you see a FUSE or "cannot mount AppImage" error, run it without mounting:
   ```bash
   ./TraceWiper-x86_64.AppImage --appimage-extract-and-run
   ```

4. **Use the app**:
   - Drag photos and videos onto the window — or use **File → Add Files** / **Add Folder**
   - Choose **Clean Metadata** or **Convert to MP4**
   - Optionally choose an output folder (by default, clean copies go next to the originals)
   - Click the big button and wait for the green summary

Clean copies are saved with `_clean` or `_converted` in the name (`photo.jpg` → `photo_clean.jpg`). If a name already exists, TraceWiper adds `_2`, `_3`, and so on. Your originals are never modified.

## Which file do I need?

Release pages have a few files. Here is the simple version:

| File | Do I need it? | What is it? |
|---|---|---|
| **`TraceWiper-x86_64.AppImage`** | **Yes — this is the app** | One self-contained file. Download, make executable, run. |
| `SHA256SUMS` | No (optional) | Checksums if you want to verify your download. |
| `provenance.json` | No (optional) | A build record showing which source commit built the release. |
| `*.sigstore.json` | No (optional) | Keyless Sigstore signature bundles for the AppImage, `SHA256SUMS`, and `provenance.json`. |
| `ffmpeg-n9.1-60-g6e8d120833.tar.gz` | **No — not needed to use TraceWiper** | Source code for the FFmpeg build that is already inside the AppImage. It is attached only because TraceWiper includes GPLv3-licensed FFmpeg, and the GPL requires us to provide its source code. You can safely ignore it unless you want to inspect or rebuild FFmpeg. |

**TraceWiper is still all-in-one.** FFmpeg, Qt, Pillow, HEIC/AVIF support, `jpegtran`, and everything else the app needs are packaged **inside** the single AppImage. The FFmpeg source archive is not a second app or an extra dependency; it is only there for license compliance.

## What does TraceWiper do?

- **Cleans photos:** removes GPS location, camera and phone details, serial numbers, timestamps, software names, comments, thumbnails, hidden text chunks, and extra bytes stuck before or after the image.
- **Cleans videos:** removes location, device/camera details, creation dates, titles, tags, chapters, cover art, extra tracks, hidden H.264/HEVC video metadata, and MP4 metadata boxes.
- **Converts videos to MP4:** by default it re-encodes to clean H.264/AAC.
- **Inspects metadata before and after cleaning:** select one file and click **Inspect...** (`Ctrl+I`) to see the GPS coordinates, camera/device serials, owner names, software, timestamps, embedded thumbnails, XMP properties, comments, video tags, chapters, cover art, and raw MP4 metadata boxes actually present. After cleaning, the same dialog shows the cleaned output and a field-by-field Removed/Remaining diff.
- **Keeps your pictures looking right:** rotated photos are straightened before the rotation info is removed. Width, height, and rotation are kept because the player needs them to display the file.
- **Handles RAW/DNG:** camera RAW files are decoded and saved as clean JPEGs. Raw sensor data and editing flexibility are not preserved.

### What it does not do

- It does **not** remove invisible pixel watermarks (such as Digimarc).
- It does **not** support SVG or PDF input. _>>> Can be added in the future if there are requests for it. As of now, the program stays as a image/video exif deleter._
- It does **not** wipe backups, cloud copies, file-manager thumbnails, or folder-level `Thumbs.db`/Spotlight databases.
- "Verified clean" means TraceWiper's documented checks passed — it is not a magic "guaranteed anonymous" button.

## Is it safe and private?

- **100% offline:** no telemetry, no logs, no network calls, no shell execution.
- **Originals are never touched:** every output is a brand-new file.
- **Checked before saving:** TraceWiper verifies each clean copy before giving it the final file name. If verification fails, the output is deleted rather than saved.
- **Privacy-first defaults:** Deep clean videos and Always re-encode to H.264/AAC are turned on by default.
- **Failed checks fail closed:** if TraceWiper cannot inspect a safety check (for example, filesystem extended attributes), it reports a failure instead of pretending the file is clean.

For the full technical details of exactly what is checked and what is out of scope, see [SECURITY.md](SECURITY.md) and the in-app **Help → What gets scanned and removed...** dialog.

## Using the app

- **Clean Metadata:** strips metadata from photos and videos. For videos, leave **Deep clean videos** checked for the strongest clean. Unchecking it keeps the video stream lossless when possible but still re-encodes audio to clean AAC.
- **Convert to MP4:** leave **Always re-encode to H.264/AAC** checked for the safest convert. Unchecking it tries smart mode: copy H.264/HEVC video when safe, re-encode audio, and transcode other codecs.
- **Metadata Inspector:** select one file and click **Inspect...** (`Ctrl+I`) to see the metadata in the source and, after cleaning, the cleaned output plus a per-field removed/remaining diff. GPS coordinates can be copied or opened in OpenStreetMap in your browser (the app itself still makes no network calls). **Copy Report** copies the plain-text report.
- **Dark mode:** header checkbox or **View → Dark Mode** (`Ctrl+D`).
- **Menus:** File (add/inspect/remove/clear/exit), View (dark mode), Help (what gets scanned and removed / how it works / about).
- Hover a finished row to see its verification report.
- Folder scans skip hidden files, symlinks, special files and previous `_clean` / `_converted` outputs, cap at 5000 files, and report skipped outputs/scan issues. Double-click a finished row to open the cleaned file.

> **Heads-up:** Cleaned copies are saved as new files. Your originals are left alone — so you can always compare or try again.

## Will it run on my Linux PC?

Most normal Linux desktops already have what TraceWiper needs.

- Linux x86_64 with X11 or Wayland
- **glibc 2.34 or newer** — check with:
  ```bash
  ldd --version | head -1
  ```
  You want a version number of 2.34 or higher.
- FUSE 2 to mount AppImages — or use `--appimage-extract-and-run` as shown above
- About **155 MB** of free disk space, plus space for your clean copies
- Standard desktop libraries (X11/Wayland, xkbcommon, xcb-cursor, GL/EGL, fontconfig/freetype, GLib/DBus, OpenSSL, libstdc++/libgcc)

On a minimal system, or if TraceWiper mentions a missing library, install these (Ubuntu/Debian names):

```bash
sudo apt install libegl1 libxkbcommon0 libxkbcommon-x11-0 libxcb-cursor0
```

Package names may be slightly different on Fedora or Arch-based distros.

**Not needed to run the AppImage:** Python, FFmpeg, Qt, build tools, or an internet connection. They are all bundled or unnecessary.

## Supported formats

- **Photos:** JPEG/JPG/JPE/JFIF, PNG/APNG, WebP, TIFF/TIF, BMP, GIF, AVIF, HEIC/HEIF, DNG and camera RAW (CR2/CR3, NEF, ARW, RAF, RW2, ORF, PEF, SRW and more)
- **Videos:** MP4, M4V, MOV/QT, 3GP, 3G2, MKV, WebM, AVI, FLV, WMV/ASF, MPG/MPEG/M2V, TS/MTS/M2TS, OGV, VOB, DIVX, F4V, MXF

## Troubleshooting

**"Permission denied" when running the AppImage**
Run `chmod +x TraceWiper-x86_64.AppImage`, then start it again.

**"Cannot mount AppImage" / FUSE error**
Run:
```bash
./TraceWiper-x86_64.AppImage --appimage-extract-and-run
```
Or install FUSE 2 from your distro.

**"GLIBC_2.34 not found" or similar**
Your Linux distribution is too old for this build; TraceWiper requires glibc 2.34 or newer.

**Qt platform plugin / xcb / xkbcommon errors**
Install the desktop libraries listed under [Will it run on my Linux PC?](#will-it-run-on-my-linux-pc), especially `libegl1 libxkbcommon0 libxkbcommon-x11-0 libxcb-cursor0`.

**Where did my clean file go?**
By default it is saved next to the source file with `_clean` or `_converted` in the name. If you chose an output folder, look there. Hover the row for details.

**Why did a file fail verification?**
TraceWiper deletes any output that fails its safety checks instead of risking a half-cleaned file. Hover the failed row or read the error to see what failed.

## Screenshots

| Classic light | Dark mode |
|---|---|
| ![Ready](docs/screenshots/ready.png) | ![Dark mode](docs/screenshots/dark.png) |
| **Convert to MP4** | **After cleaning** |
| ![Convert mode](docs/screenshots/convert.png) | ![Done](docs/screenshots/done.png) |

**Help → What gets scanned and removed** — every field listed individually with a plain-language description and whether it is removed, partially covered, or not covered yet:

![Help dialog](docs/screenshots/help.png)

## Technical notes and limits

<details>
<summary><strong>Click to expand: what "verified clean" covers, and known limits</strong></summary>

- **Photos:** JPEG/PNG/WebP/TIFF/GIF/BMP/AVIF/HEIC metadata is stripped and verified. JPEG keeps only structural markers (plus one exact canonical 12-byte Adobe APP14 color marker on four-component CMYK/YCCK JPEGs); noncanonical, duplicate, or three-component APP14 payloads and all other non-structural markers are removed and flagged. HEIF/AVIF boxes are structurally audited, GIF accepts only Graphic Control/NETSCAPE extensions, TIFF/DNG fails closed if tifffile is unavailable, and filesystem xattr inspection errors fail closed.
- **Videos:** ffprobe tags/streams/chapters, fail-closed raw MP4 boxes (including fragmented `moof`/`traf` and custom/malformed boxes), H.264/HEVC SEI and non-structural NAL auditing (legitimate EOS/EOB terminator NALs are preserved), an AAC audio check after re-encoding, and filesystem xattrs are audited. Audio is never copied directly because AAC/AC-3/E-AC-3 in-band metadata cannot be structurally audited. If FFmpeg reports that an input audio codec has no decoder (for example Apple APAC spatial audio in some iPhone MOV files), that track is skipped and reported while the video and decodable audio are still cleaned and verified. High-resolution deep-clean transcodes bound x264 frame threads (8 for 4K, 4 for 8K and above) so they fit the child memory limit.
- **Metadata Inspector:** read-only bounded inspection of the same supported formats (refuses symlinks/oversized files, limits fields/value length, uses bounded EXIF/TIFF/PNG/WebP/MP4 parsers and regex-only XMP extraction with no XML parser, and renders all values as plain text). It never makes network calls; the OpenStreetMap button opens your browser only when clicked.
- **MP4 outputs:** only an empty `udta/meta/hdlr + empty ilst` shell and empty `free`/`skip` padding may remain. Any non-empty metadata/padding box, malformed/truncated structure, unknown top-level/child box, or oversized audited section fails verification.
- **Retained non-identifying fields:** stream language tag (normalized to `und`), generic handler names (`VideoHandler`/`SoundHandler`/`DataHandler`), display width/height/rotation, and empty MP4 metadata/padding shells (no entries/payload).
- **HDR:** Deep clean copies color primaries/transfer/space tags and encodes HDR10/HLG as 10-bit H.264. SEI-based HDR10 mastering-display/CLL metadata, HDR10+ dynamic metadata, and Dolby Vision are removed. 10-bit H.264 playback compatibility varies.
- **PNG color metadata:** `gAMA`, `sRGB`, `cHRM`, `cICP`, `mDCV`, `cLLI`, and ICC profiles are removed for privacy; HDR/wide-gamut PNG appearance may change.
- **AVIF/HEIC:** re-encoded as single images; multi-image bursts keep the first frame (noted in the result).
- **RAW/DNG:** decoded to clean JPEGs; raw sensor data and RAW editing flexibility are not preserved.
- **Not covered yet:** SVG, PDF, folder-level `Thumbs.db`/Spotlight databases, and invisible pixel watermarks (for example Digimarc).
- **AppImage compatibility:** bundled ELF files require glibc 2.34 or newer (checked in CI; no container/Docker build is used). Standard desktop libraries come from your distribution.
- **Responsibilities:** outputs are written to 0600 temp files in a 0700 private work directory anchored by an open directory descriptor (`/proc/self/fd/N`), verified, then published without overwriting (atomic hard link, or atomic `renameat2(RENAME_NOREPLACE)` from a staged copy). Writes use `O_NOFOLLOW` or an inherited output file descriptor, so planted symlinks are never followed. Filesystems supporting neither hard links nor atomic rename fail closed. Output permissions are never wider than the source file and the process umask (0600 fallback), and group/world-writable output directories without the sticky bit are refused. Published files are re-audited for xattrs.
- **Resource limits:** default 256 MB image input / 512 MB output (raised from the initial 128/256 MB hardening cut; source builds can raise the byte limits with `TRACEWIPER_MAX_IMAGE_INPUT_MB` / `TRACEWIPER_MAX_IMAGE_OUTPUT_MB`), 100 megapixels total decoded image pixels (max 4096 frames), 8 GB video input / 32 GB output budgets, child memory/file-size rlimits (defaults 8 GB AS / 32 GB FSIZE, clamped; overridable via `TRACEWIPER_CHILD_AS_MB` / `TRACEWIPER_CHILD_FSIZE_MB` in source builds), FFmpeg deadlines with process-group kill, minimal child environment, and capped child stderr. `TRACEWIPER_*` environment overrides are ignored in the frozen AppImage. There is no seccomp/bubblewrap sandbox yet.
- **Dependency advisory note:** Pillow 13.0.0 is listed for CVE-2026-137940 in `ImageMath` divide/modulo; TraceWiper does not import `ImageMath` (enforced by a source AST guard in CI, a regression test, and the self-test), and a scheduled `pip-audit` workflow (hash-locked tooling) fails on new dependency advisories. The known CVE is suppressed only while the source guard passes.

</details>

## For developers: building from source

You only need this section if you want to build the AppImage yourself.

Portable release build (recommended):

```bash
./scripts/fetch_vendor.sh
./scripts/fetch_ffmpeg_source.sh dist
./scripts/setup_portable_build.sh
./packaging/build_appimage.sh
tmp="$(mktemp -d)"
(cd "$tmp" && "$OLDPWD/dist/TraceWiper-x86_64.AppImage" --appimage-extract >/dev/null)
python3 ./scripts/check_glibc_max.py "$tmp/squashfs-root" 2.34
rm -rf "$tmp"
```

Release builds (`TRACEWIPER_RELEASE_BUILD=1`) require `.venv-portable`; local dev builds may use `.venv-portable`, `.venv`, or the active PyInstaller environment. CI uses `.venv-portable` created from the pinned standalone Python 3.13 and `requirements.lock` (generated with Python 3.13, using PySide6-Essentials). The build re-verifies all vendor hashes with `--verify-only` and bundles no host fallback binaries. For running from source or development:

```bash
python3 -m venv --system-site-packages .venv
.venv/bin/pip install -r requirements-dev.txt
PYTHONPATH=src .venv/bin/python app.py
.venv/bin/python -m pytest -q
```

Diagnostics: `./dist/TraceWiper-x86_64.AppImage --version`, `--self-test [video]`, `--smoke-test`.

**Vendor pins:** `scripts/fetch_vendor.sh` uses immutable, versioned URLs with fixed SHA-256 hashes: FFmpeg-Builds shared-library archive at autobuild tag `autobuild-2026-12-25-12-42`, appimagetool 1.9.1, type2 runtime 20251108, and Debian bookworm `libjpeg-turbo-progs`/`libjpeg62-turbo` packages. `scripts/fetch_ffmpeg_source.sh` fetches the exact corresponding FFmpeg source archive from the byte-stable GitHub archive URL. `GPLv3.txt` is hash-verified, `readme.txt` is regenerated/verified, and both hashes are recorded in `provenance.json`. A mismatch aborts the build.

### Tests

Latest full local run (v1.1.0, portable Python 3.13 environment with PySide6-Essentials, bundled FFmpeg n9.1 and built AppImage, with `TRACEWIPER_DEMO_MOV` supplied): **184 passed, 1 skipped** (DNG sample optional).

Reproducible synthetic-only counts (optional-fixture tests skip automatically when the variables are unset or the files are missing):

- Local checkout with vendor tools and AppImage built, no demo clip: **178 passed, 7 skipped**
- Public CI `test` job (no vendor tools or AppImage in that job): **173 passed, 12 skipped**
- Public CI release job pre-build run (excluding packaging tests, before vendor fetch): **166 passed, 6 skipped**
- Public CI AppImage job packaging tests after build: **10 passed, 3 skipped** (demo-dependent tests skipped)

Coverage includes metadata-inspector parsing and before/after removed/remaining diffs (JPEG EXIF/GPS/owner/serial/lens/thumbnail/XMP, camera-style TIFF IFD layouts, PNG/WebP/TIFF/GIF/BMP/APNG/AVIF/HEIC, MP4/MOV video tags/GPS/chapters/cover art/raw MP4 boxes), sanitization and size/field limits, XMP/PNG-text bounds, symlink/oversize/malformed-EXIF refusal, missing-decoder audio-track retry (Apple APAC-style) for clean/convert, 4K x264 thread bounds, the AppImage normal-launch survival test, all image formats and EXIF orientations, extended owner/serial/lens EXIF, CMYK JPEGs and adversarial/noncanonical/duplicate APP14 payloads, non-structural JPEG marker stripping, leading/trailing JPEG data, filesystem xattrs and xattr-error fail-closed behavior, oversized sparse inputs and multi-frame memory budgets, atomic/inode-validated publication fallback and permission preservation, stale workdir sweep, inspector fail-closed sentinel, source inode re-check, RAW/DNG decoding and metadata removal, APNG/animated WebP/GIF, multi-page TIFF, AVIF/HEIC structural box audit, malformed/truncated WebP RIFF rejection, a video format matrix (MOV/MP4/MKV/WebM/AVI/OGV/FLV/TS/WMV/MXF/HEVC/ProRes), fail-closed raw MP4 box audits including fragmented `moof`/`traf` and custom/malformed boxes, input budget and stream validation, audio re-encode verification, FFmpeg timeout/process-group kill regression, structural lossless fallbacks, XMP-only orientation, truncated JPEGs, GIF structural trailing-data checks, bounded PNG text decompression, random marker bytes in mdat (no false positives), Help metadata-policy dialog, folder scan symlink/cap reporting, double-click output opening, the Qt GUI offscreen, lock/ImageMath checks, demo-free self-test, glibc baseline checking, and the built AppImage.

### Project layout

```
app.py                    launcher / PyInstaller entry point
src/tracewiper/core/       image + video cleaning, conversion, verification
src/tracewiper/gui/        main window, widgets, worker, themes, resources
packaging/                PyInstaller spec, AppRun, .desktop, build script
scripts/fetch_vendor.sh   pinned SHA-256 vendor tools (FFmpeg/appimagetool/runtime/jpegtran)
scripts/fetch_ffmpeg_source.sh  exact corresponding FFmpeg source archive
scripts/setup_portable_build.sh pinned standalone Python + hash-locked requirements
scripts/check_glibc_max.py verifies bundled ELF GLIBC symbol baseline
requirements.lock         fully resolved, hash-locked Python dependencies
.github/workflows/        CI tests, AppImage build/self-test, tagged release publishing
docs/release-notes/       curated notes and shared download note used by the release workflow
SECURITY.md               threat model, verification scope, build integrity
packaging/licenses/       bundled LGPL-3.0 and libjpeg-turbo notices
tests/                    pytest suite and media fixture factory
docs/screenshots/         UI screenshots
dist/                     local AppImage/release assets (git-ignored)
vendor/                   local FFmpeg/FFprobe/appimagetool/runtime/jpegtran/libjpeg (git-ignored)
```

## License

TraceWiper is source-available under **MITNC-1.1 (MIT + No Capture)** — see [LICENSE](LICENSE). This is not an OSI open-source license. Third-party components remain under their own licenses.

The AppImage is an aggregate that bundles separate third-party programs, including a GPLv3 FFmpeg build. Full notices, license texts and the written offer for corresponding source are in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). The exact FFmpeg source archive is attached to each release as `ffmpeg-n9.1-60-g6e8d120833.tar.gz` for GPLv3 compliance — **you do not need it to run TraceWiper**. This is not legal advice; MITNC's restrictions do not override third-party licenses.

Security reporting and threat model: [SECURITY.md](SECURITY.md).
