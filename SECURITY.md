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
  accidental resource exhaustion. Native helpers still run with the user's
  privileges: there is no seccomp/bubblewrap sandbox yet, so a memory-safety bug
  in a bundled native parser has the same impact as any local media-player bug.
- **Outputs:** written to 0600 files inside a 0700 private temporary directory
  in the destination directory, verified before publish, then published without
  overwriting. Publication uses an atomic hard link when supported, otherwise a
  private copy staged in the destination filesystem and published with
  atomic `renameat2(RENAME_NOREPLACE)`. On the rare filesystem supporting
  neither hard links nor `RENAME_NOREPLACE`, an exclusive-create copy is the
  documented last resort and is not atomic. Shared attacker-writable output
  directories are outside the supported threat model; use a private directory.
- **Frozen AppImage:** only bundled FFmpeg/FFprobe (including the bundled
  `libav*.so*` shared libraries) and jpegtran are used; environment overrides,
  `APPDIR`, and `PATH` are ignored when frozen.
- **Not a forensic wipe:** filesystem journals, thumbnails, recent-file lists,
  cloud sync versions and invisible pixel watermarks are outside its scope.

## Verification scope

"Verified clean" means the documented checks below passed for that output; it
is not a universal anonymity guarantee.

- **Images:** JPEG APPn/COM marker audit (only one exact canonical 12-byte Adobe
  APP14 is allowed, and only on four-component CMYK/YCCK JPEGs), trailing/leading
  data, PNG/WebP chunk allowlists and exact RIFF consumption, GIF trailer
  structure, TIFF tag audit, Pillow-readable EXIF/info, and filesystem xattrs.
- **Videos:** ffprobe container/stream tags and chapters, primary video/audio
  streams only, H.264/HEVC SEI absence, fail-closed raw ISO-BMFF box auditing
  (including recursive `moof`/`traf` fragments, malformed/truncated/unknown
  boxes, and size-limited sections), AAC audio codec check after fresh audio
  re-encoding, and filesystem xattrs.
- **Audio:** AAC/AC-3/E-AC-3 in-band metadata (for example AAC fill elements,
  AC-3 `addbsi`, E-AC-3 EMDF) is not structurally audited. TraceWiper therefore
  never copies audio: lossless-video and smart-conversion modes copy only an
  audited H.264/HEVC video bitstream and re-encode audio to fresh AAC.
- **Xattrs:** inspection errors are reported as inconclusive verification
  failures, never as clean.
- **Limits:** invisible pixel watermarks (for example Digimarc) are not removed,
  and formats listed under "Not covered yet" in the in-app Help are unsupported.

## Build and release integrity

- `scripts/fetch_vendor.sh` pins SHA-256 hashes for immutable, versioned vendor
  URLs: FFmpeg-Builds autobuild tag `autobuild-2026-12-25-12-42`, appimagetool
  1.9.1, and Debian bookworm jpegtran/libjpeg-turbo packages.
- `scripts/setup_portable_build.sh` pins the python-build-standalone archive and
  installs `requirements.lock` with `--require-hashes`. The resulting AppImage
  targets `GLIBC_2.34` or newer; CI verifies the bundled ELF symbol baseline.
- CI pins GitHub Actions to reviewed commit SHAs. Tagged releases are built and
  published by `.github/workflows/release.yml` from the tagged commit, with
  checksums and a SLSA-style `provenance.json`; public repositories also get a
  GitHub artifact attestation. Tags/release artifacts are not GPG/minisign
  signed by the maintainer.
- Third-party dependency advisories are tracked manually; Pillow 13.0.0 is
  affected by CVE-2026-137940 in `ImageMath` divide/modulo, operations TraceWiper
  does not use.

## Known limits

See the "Notes and limits" section of README.md and the in-app Help dialog.
