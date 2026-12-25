#!/usr/bin/env bash
# Build TraceWiper as a self-contained, double-clickable AppImage.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

# Use an explicit PyInstaller, the portable build venv, .venv, or the active
# environment (resolved consistently by the release CI job).
if [ -n "${TRACEWIPER_PYINSTALLER:-}" ]; then
    PYINSTALLER_CMD=("$TRACEWIPER_PYINSTALLER")
elif [ -x "$ROOT/.venv-portable/bin/pyinstaller" ]; then
    PYINSTALLER_CMD=("$ROOT/.venv-portable/bin/pyinstaller")
elif [ -x "$ROOT/.venv/bin/pyinstaller" ]; then
    PYINSTALLER_CMD=("$ROOT/.venv/bin/pyinstaller")
elif command -v pyinstaller >/dev/null 2>&1; then
    PYINSTALLER_CMD=("$(command -v pyinstaller)")
elif command -v python3 >/dev/null 2>&1; then
    PYINSTALLER_CMD=("$(command -v python3)" "-m" "PyInstaller")
else
    PYINSTALLER_CMD=()
fi

FFMPEG="$ROOT/vendor/ffmpeg/bin/ffmpeg"
FFPROBE="$ROOT/vendor/ffmpeg/bin/ffprobe"
APPIMAGETOOL="$ROOT/vendor/appimagetool-x86_64.AppImage"
APPIMAGE_RUNTIME="$ROOT/vendor/runtime-x86_64"
OUT="$ROOT/dist/TraceWiper-x86_64.AppImage"

JPEGTRAN="${TRACEWIPER_JPEGTRAN:-}"
if [ -z "$JPEGTRAN" ] && [ -x "$ROOT/vendor/jpegtran" ]; then
    JPEGTRAN="$ROOT/vendor/jpegtran"
fi
if [ -z "$JPEGTRAN" ]; then
    JPEGTRAN="$(command -v jpegtran || true)"
fi

LIBJPEG="${TRACEWIPER_LIBJPEG:-}"
if [ -z "$LIBJPEG" ] && [ -f "$ROOT/vendor/libjpeg.so.62" ]; then
    LIBJPEG="$ROOT/vendor/libjpeg.so.62"
fi
if [ -z "$LIBJPEG" ] && [ -f "$ROOT/vendor/libjpeg.so.8" ]; then
    LIBJPEG="$ROOT/vendor/libjpeg.so.8"
fi
if [ -z "$LIBJPEG" ]; then
    LIBJPEG="$(ldconfig -p 2>/dev/null | awk '/libjpeg\.so\.(62|8) /{if (!found) {print $NF; found=1}}')"
fi
if [ -z "$LIBJPEG" ]; then
    for candidate in /usr/lib/libjpeg.so.8 /usr/lib/x86_64-linux-gnu/libjpeg.so.8 \
                     /usr/lib/x86_64-linux-gnu/libjpeg.so.62 /usr/lib64/libjpeg.so.8; do
        if [ -e "$candidate" ]; then LIBJPEG="$candidate"; break; fi
    done
fi

if [ "${#PYINSTALLER_CMD[@]}" -eq 0 ]; then
    echo "Missing build dependency: PyInstaller (install requirements-dev.txt or run scripts/setup_portable_build.sh)" >&2
    exit 1
fi
for required in "$FFMPEG" "$FFPROBE" "$APPIMAGETOOL" "$APPIMAGE_RUNTIME"; do
    if [ ! -e "$required" ]; then
        echo "Missing build dependency: $required (run scripts/fetch_vendor.sh)" >&2
        exit 1
    fi
done
if [ -z "$JPEGTRAN" ] || [ ! -x "$JPEGTRAN" ]; then
    echo "Missing jpegtran (run scripts/fetch_vendor.sh or install libjpeg-turbo-progs)." >&2
    exit 1
fi
if [ -z "$LIBJPEG" ] || [ ! -e "$LIBJPEG" ]; then
    echo "Missing libjpeg shared library (run scripts/fetch_vendor.sh or install libjpeg-turbo)." >&2
    exit 1
fi

if [ "$JPEGTRAN" != "$ROOT/vendor/jpegtran" ]; then
    cp "$JPEGTRAN" "$ROOT/vendor/jpegtran"
fi
chmod +x "$ROOT/vendor/jpegtran"
LIB_BASENAME="$(basename "$LIBJPEG")"
if [ "$LIBJPEG" != "$ROOT/vendor/$LIB_BASENAME" ]; then
    cp "$(readlink -f "$LIBJPEG")" "$ROOT/vendor/$LIB_BASENAME"
fi
export TRACEWIPER_JPEGTRAN="$ROOT/vendor/jpegtran"
export TRACEWIPER_LIBJPEG="$ROOT/vendor/$LIB_BASENAME"

echo "[1/4] Running PyInstaller..."
rm -rf "$ROOT/build/pyinstaller-dist" "$ROOT/build/pyinstaller-work"
"${PYINSTALLER_CMD[@]}" \
    --noconfirm \
    --clean \
    --distpath "$ROOT/build/pyinstaller-dist" \
    --workpath "$ROOT/build/pyinstaller-work" \
    "$ROOT/packaging/tracewiper.spec"

echo "[2/4] Assembling AppDir..."
APPDIR="$ROOT/build/TraceWiper.AppDir"
rm -rf "$APPDIR"
mkdir -p "$APPDIR/usr/bin" "$APPDIR/usr/share/applications" \
         "$APPDIR/usr/share/icons/hicolor/256x256/apps" \
         "$APPDIR/usr/share/icons/hicolor/512x512/apps"
cp -a "$ROOT/build/pyinstaller-dist/tracewiper/." "$APPDIR/usr/bin/"
cp "$ROOT/packaging/AppRun" "$APPDIR/AppRun"
chmod +x "$APPDIR/AppRun"
cp "$ROOT/packaging/tracewiper.desktop" "$APPDIR/tracewiper.desktop"
cp "$ROOT/packaging/tracewiper.desktop" "$APPDIR/usr/share/applications/tracewiper.desktop"
cp "$ROOT/assets/tracewiper.png" "$APPDIR/tracewiper.png"
cp "$ROOT/assets/tracewiper.png" "$APPDIR/usr/share/icons/hicolor/256x256/apps/tracewiper.png"
cp "$ROOT/assets/tracewiper-512.png" "$APPDIR/usr/share/icons/hicolor/512x512/apps/tracewiper.png"
ln -sf tracewiper.png "$APPDIR/.DirIcon"

echo "[3/4] Building AppImage..."
mkdir -p "$ROOT/dist"
rm -f "$OUT"
ARCH=x86_64 "$APPIMAGETOOL" --appimage-extract-and-run --no-appstream \
    --runtime-file "$APPIMAGE_RUNTIME" "$APPDIR" "$OUT"

echo "[4/4] Done:"
ls -lh "$OUT"
