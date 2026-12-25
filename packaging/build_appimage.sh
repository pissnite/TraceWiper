#!/usr/bin/env bash
# Build TraceWiper as a self-contained, double-clickable AppImage.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

# Release builds must use the pinned portable environment; dev builds may use
# .venv or the active environment.
if [ "${TRACEWIPER_RELEASE_BUILD:-0}" = "1" ]; then
    PYINSTALLER_CMD=("$ROOT/.venv-portable/bin/pyinstaller")
elif [ -n "${TRACEWIPER_PYINSTALLER:-}" ]; then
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
JPEGTRAN="$ROOT/vendor/jpegtran"
LIBJPEG="$ROOT/vendor/libjpeg.so.62"
OUT="$ROOT/dist/TraceWiper-x86_64.AppImage"

# Re-verify every pinned vendor artifact and never fall back to host binaries.
"$ROOT/scripts/fetch_vendor.sh" --verify-only

if [ "${#PYINSTALLER_CMD[@]}" -eq 0 ] || [ ! -x "${PYINSTALLER_CMD[0]}" ]; then
    echo "Missing build dependency: PyInstaller (run scripts/setup_portable_build.sh)" >&2
    exit 1
fi
for required in "$FFMPEG" "$FFPROBE" "$APPIMAGETOOL" "$APPIMAGE_RUNTIME" "$JPEGTRAN" "$LIBJPEG"; do
    if [ ! -e "$required" ]; then
        echo "Missing build dependency: $required (run scripts/fetch_vendor.sh)" >&2
        exit 1
    fi
done
if [ ! -x "$JPEGTRAN" ]; then
    echo "Missing executable jpegtran: $JPEGTRAN" >&2
    exit 1
fi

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
