# Security policy

## Reporting

Please report vulnerabilities through GitHub's private vulnerability reporting
on this repository (Security → Report a vulnerability). Do not open a public
issue for an unfixed vulnerability. No personal email address is published.

## Threat model

TraceWiper is a local, offline media cleaner. It does not use the network, does
not write logs or telemetry, and never modifies originals.

- **Inputs:** untrusted image/video files are parsed by Pillow, rawpy/LibRaw,
  FFmpeg and TraceWiper's own JPEG/PNG/WebP/MP4 parsers. Input and output byte
  budgets, decoded-pixel/memory estimates, FFmpeg processing deadlines,
  process-group cancellation, and core/CPU (optionally AS/FSIZE) rlimits reduce
  accidental resource exhaustion. The read-only Metadata Inspector applies the
  same input byte budgets, refuses symlinks/non-regular files (`O_NOFOLLOW`),
  bounds EXIF/TIFF/MP4/PNG-text parsing, limits field count/value length, and
  extracts XMP with bounded regular expressions rather than an XML parser.
  Displayed values are rendered as plain text and truncated; no metadata value
  is interpreted as HTML. Native helpers still run with the user's
  privileges: there is no seccomp/bubblewrap sandbox yet, so a memory-safety bug
  in a bundled native parser has the same impact as any local media-player bug.
- **Outputs:** written to 0600 files inside a 0700 private temporary directory
  in the destination directory anchored by an open directory descriptor
  (`/proc/self/fd/N`), verified before publish, then published without
  overwriting. Temp writes use `O_NOFOLLOW` or an inherited output file
  descriptor passed to FFmpeg (`/proc/self/fd/N`), so a symlink planted at the
  temp path is never followed. Publication uses an atomic hard link when
  supported, otherwise a private copy staged in the destination filesystem and
  published with atomic `renameat2(RENAME_NOREPLACE)`. Filesystems supporting
  neither fail closed instead of publishing a non-atomic partial file. Output permissions
  are never wider than the source file and the process umask (falling back to
  0600). Group/world-writable destination directories without the sticky bit
  are refused. Stale `.tracewiper-*` work directories are swept at the start of
  a batch, and tracked work directories are removed on exit/SIGTERM.
- **Metadata Inspector:** metadata inspection is local and read-only. It makes
  no network requests. The "Open in OpenStreetMap" button only opens a URL in
  the user's browser when explicitly clicked; no coordinates are sent by
  TraceWiper itself.
- **Frozen AppImage:** only bundled FFmpeg/FFprobe (including the bundled
  `libav*.so*` shared libraries) and jpegtran are used; `TRACEWIPER_*`
  environment overrides are ignored and `AppRun` clears `LD_PRELOAD`,
  `PYTHONPATH`, `PYTHONHOME`, and caller-supplied `APPDIR`/`PATH`/
  `LD_LIBRARY_PATH` overrides. Production FFmpeg runs use the strict
  `file,crypto,data` protocol whitelist; the self-test's `lavfi` override is
  confined to synthesizing its probe clip, and a separate real-file probe
  asserts the strict production default.
- **Not a forensic wipe:** filesystem journals, thumbnails, recent-file lists,
  cloud sync versions and invisible pixel watermarks are outside its scope.

## Verification scope

"Verified clean" means the documented checks below passed for that output; it
is not a universal anonymity guarantee.

- **Images:** JPEG structural-marker allowlist (APPn/COM and other
  non-structural markers are stripped and flagged; only one exact canonical
  12-byte Adobe APP14 is allowed, and only on four-component CMYK/YCCK JPEGs),
  leading/trailing data, PNG/WebP chunk allowlists and exact RIFF consumption,
  GIF structural trailer audit (only Graphic Control and NETSCAPE2.0
  extensions), TIFF/DNG tag audit (fails closed when tifffile is unavailable),
  HEIF/AVIF ISO-BMFF box audit, Pillow-readable EXIF/info, and filesystem
  xattrs. Input and output byte budgets, frame count/pixel/memory budgets, and
  single-read verification bound resource use.
- **Videos:** ffprobe container/stream tags and chapters, allowed input
  container formats, primary video/audio streams only, H.264/HEVC SEI and
  non-structural NAL absence, fail-closed raw ISO-BMFF box auditing (including
  recursive `moof`/`traf` fragments, stsd/sample-entry/hdlr/ftyp validation,
  malformed/truncated/unknown boxes, compressor-name stripping verification,
  and depth/size/deadline limits), AAC audio codec check after fresh audio
  re-encoding, and filesystem xattrs. Legitimate H.264 EOS/EOSTREAM (types
  10/11) and HEVC EOS/EOB (types 36/37) terminator NALs are preserved as
  structural. Stream language tags are validated and normalized to `und`.
- **Audio:** AAC/AC-3/E-AC-3 in-band metadata (for example AAC fill elements,
  AC-3 `addbsi`, E-AC-3 EMDF) is not structurally audited. TraceWiper therefore
  never copies audio: lossless-video and smart-conversion modes copy only an
  audited H.264/HEVC video bitstream and re-encode audio to fresh AAC.
- **Xattrs:** inspection errors are reported as inconclusive verification
  failures, never as clean. Published files are re-audited after atomic
  publication.
- **Inspection errors:** if image metadata inspection fails, the result reports
  an explicit "could not inspect" sentinel rather than claiming no metadata was
  found.
- **Limits:** invisible pixel watermarks (for example Digimarc) are not removed,
  and formats listed under "Not covered yet" in the in-app Help are unsupported.

## Build and release integrity

- `scripts/fetch_vendor.sh` pins SHA-256 hashes for immutable, versioned vendor
  URLs: FFmpeg-Builds autobuild tag `autobuild-2026-12-25-12-42`, appimagetool
  1.9.1, and Debian bookworm jpegtran/libjpeg-turbo packages. The build script
  re-verifies every vendor artifact with `--verify-only` and never falls back to
  host binaries. FFmpeg `GPLv3.txt` is hash-verified and `readme.txt` is
  regenerated/verified on every run.
- `scripts/fetch_ffmpeg_source.sh` uses the byte-stable
  `https://github.com/FFmpeg/FFmpeg/archive/<sha>.tar.gz` URL with a pinned
  SHA-256 hash.
- `scripts/setup_portable_build.sh` pins the python-build-standalone archive and
  installs `requirements.lock` (generated with Python 3.13) with
  `--only-binary :all:` and `--require-hashes`. Default image budgets are 256 MB
  compressed input / 512 MB output and 100 megapixels total; source builds can
  raise the byte limits with `TRACEWIPER_MAX_IMAGE_INPUT_MB` /
  `TRACEWIPER_MAX_IMAGE_OUTPUT_MB`. The resulting AppImage targets
  `GLIBC_2.34` or newer; CI extracts the shipped AppImage and verifies its ELF
  symbol baseline (the checker fails closed if objdump or required files are
  missing).
- CI pins GitHub Actions to reviewed commit SHAs and uses least-privilege jobs:
  the release workflow separates build, attestation and publish jobs, sets
  `persist-credentials: false`, enforces concurrency, refuses to overwrite an
  existing release, uploads to a draft, re-downloads and verifies checksums,
  provenance and Sigstore bundles before publishing, and records vendor license
  hashes in `provenance.json`. Public repositories also get a GitHub artifact
  attestation. The `release` environment requires reviewer approval and tag
  protection rulesets block tag deletion/update. The AppImage, `SHA256SUMS` and
  `provenance.json` are keyless-signed with Sigstore/cosign (OIDC) and the
  `.sigstore.json` bundles are attached to the release; verify with
  `cosign verify-blob --bundle ... --certificate-identity-regexp ...`.
- `.github/dependabot.yml` tracks pip and GitHub Actions updates, and a scheduled
  `.github/workflows/security.yml` installs hash-locked `pip-audit` from
  `requirements-audit.lock`, first runs `scripts/check_no_imagemath.py` (AST
  guard failing if any source imports `PIL.ImageMath`), and then runs
  `pip-audit -r requirements.lock`. Pillow 13.0.0 is affected by
  CVE-2026-137940 in `ImageMath` divide/modulo; that advisory is suppressed only
  while the source guard passes, and any other finding fails the job. The guard
  is also a regression test and the frozen self-test checks `sys.modules`.

## Known limits

See the "Notes and limits" section of README.md and the in-app Help dialog.
