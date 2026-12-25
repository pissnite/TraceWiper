#!/usr/bin/env bash
# Download the exact corresponding FFmpeg source archive for the pinned build.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT_DIR="${1:-$ROOT/dist}"
SOURCE_URL="https://github.com/FFmpeg/FFmpeg/archive/6e8d12083321657c87c12cb0312bc865005d3683.tar.gz"
SOURCE_SHA256="0f3628e8c598be73b22d0f0d84ad548647f0a30e56d46ece072087363db9db2d"
OUT="$OUT_DIR/ffmpeg-n9.1-60-g6e8d120833.tar.gz"
TMP=""
cleanup() { [ -n "$TMP" ] && rm -f "$TMP"; return 0; }
trap cleanup EXIT

mkdir -p "$OUT_DIR"
if [ ! -f "$OUT" ]; then
    TMP="$(mktemp "$OUT_DIR/.ffmpeg-source-XXXXXX")"
    curl -fL --retry 3 -o "$TMP" "$SOURCE_URL"
    actual="$(sha256sum "$TMP" | awk '{print $1}')"
    if [ "$actual" != "$SOURCE_SHA256" ]; then
        echo "SHA256 mismatch for downloaded FFmpeg source" >&2
        echo "  expected: $SOURCE_SHA256" >&2
        echo "  actual:   $actual" >&2
        exit 1
    fi
    mv -f "$TMP" "$OUT"
    TMP=""
fi
actual="$(sha256sum "$OUT" | awk '{print $1}')"
if [ "$actual" != "$SOURCE_SHA256" ]; then
    echo "SHA256 mismatch for $OUT" >&2
    echo "  expected: $SOURCE_SHA256" >&2
    echo "  actual:   $actual" >&2
    exit 1
fi
echo "FFmpeg source archive verified: $OUT"
