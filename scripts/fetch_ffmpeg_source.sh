#!/usr/bin/env bash
# Download the exact corresponding FFmpeg source archive for the pinned build.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT_DIR="${1:-$ROOT/dist}"
SOURCE_URL="https://api.github.com/repos/FFmpeg/FFmpeg/tarball/6e8d12083321657c87c12cb0312bc865005d3683"
SOURCE_SHA256="4a9fcb568683d5a33cdba0ce9f9d75b03ddf583e3062ec74ffd6e541af3f58d4"
OUT="$OUT_DIR/ffmpeg-n9.1-60-g6e8d120833.tar.gz"

mkdir -p "$OUT_DIR"
if [ ! -f "$OUT" ]; then
    curl -fL --retry 3 -o "$OUT" "$SOURCE_URL"
fi
actual="$(sha256sum "$OUT" | awk '{print $1}')"
if [ "$actual" != "$SOURCE_SHA256" ]; then
    echo "SHA256 mismatch for $OUT" >&2
    echo "  expected: $SOURCE_SHA256" >&2
    echo "  actual:   $actual" >&2
    exit 1
fi
echo "FFmpeg source archive verified: $OUT"
