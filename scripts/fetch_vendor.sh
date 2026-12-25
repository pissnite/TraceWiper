#!/usr/bin/env bash
# Download and verify the pinned binary build tools that are not committed to git.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENDOR="$ROOT/vendor"
VERIFY_ONLY=0
if [ "${1:-}" = "--verify-only" ]; then
    VERIFY_ONLY=1
fi
TMP_FF=""
TMP_JP=""
TMP_DEB=""
cleanup() {
    [ -n "$TMP_FF" ] && rm -rf "$TMP_FF"
    [ -n "$TMP_JP" ] && rm -rf "$TMP_JP"
    [ -n "$TMP_DEB" ] && rm -rf "$TMP_DEB"
    return 0
}
trap cleanup EXIT
if [ "$VERIFY_ONLY" = "0" ]; then
    mkdir -p "$VENDOR"
fi
if [ ! -d "$VENDOR" ]; then
    echo "Missing vendor directory: $VENDOR (run scripts/fetch_vendor.sh)" >&2
    exit 1
fi

# Immutable FFmpeg-Builds autobuild tag + versioned shared-library asset.
# Shared libraries avoid duplicating the same FFmpeg code in both binaries.
FFMPEG_TAG="autobuild-2026-12-25-12-42"
FFMPEG_ASSET="ffmpeg-n9.1-60-g6e8d120833-linux64-gpl-shared-9.1.tar.xz"
FFMPEG_URL="https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/download/${FFMPEG_TAG}/${FFMPEG_ASSET}"
FFMPEG_ARCHIVE_SHA256="befec891bfe2a7dc72d80b0cbd933d3dbebc21dd179c91aca5829bed799e0459"
FFMPEG_BIN_SHA256="7b0eeba166a385f0dd611f3988c0b3bfd9d18d0c95c700938c415cfd4d48346b"
FFPROBE_BIN_SHA256="76dee8279478745a99cbfa6bd971030e4d40d4c737b2c406b451d6ed94fc715b"
FFMPEG_LIB_SHA256_LINES="
libavcodec.so.63 48000a7932ca798ac610082cb975849ce09ddbd69af83b9b873198d79be5c785
libavdevice.so.63 5d7b6bfcce380393cd3a974eb42da9c6d31ab6152c2163d7887458d2285944bb
libavfilter.so.12 fb952a120cbbe7e443bd0be6b5a04ccfa7cb9e487e9bfeddd3e081f11a39f868
libavformat.so.63 98261d2c8fdd311e20c94e1093179b267eb25ba79f14032a8c37457249a6802c
libavutil.so.61 9b323c948f6d551dd1e445a92620d4c6964ce4553f57093c57ccb49006b3055d
libswresample.so.7 267ca9dcca05f803d55ff3a35e7b50646d125af7357c32cdd47fe09ab6775914
libswscale.so.10 0f14a01c840238b6f18fe9f1ee315ae2357b89c3784a7a965652245cb04aa66f
"
# Exact corresponding FFmpeg source for the build above (commit 6e8d120833).
FFMPEG_SOURCE_URL="https://github.com/FFmpeg/FFmpeg/archive/6e8d12083321657c87c12cb0312bc865005d3683.tar.gz"
FFMPEG_SOURCE_SHA256="0f3628e8c598be73b22d0f0d84ad548647f0a30e56d46ece072087363db9db2d"
FFMPEG_GPLV3_SHA256="8ceb4b9ee5adedde47b31e975c1d90c73ad27b6b165a1dcd80c7c545eb65b903"
FFMPEG_README_SHA256="4a2e018f0512b7bdc2da73453395778ce1bca1e01bfd7db0d7f133bd3203eb02"

# Immutable appimagetool release (not the rolling continuous tag).
APPIMAGETOOL_URL="https://github.com/AppImage/appimagetool/releases/download/1.9.1/appimagetool-x86_64.AppImage"
APPIMAGETOOL_SHA256="ed4ce84f0d9caff66f50bcca6ff6f35aae54ce8135408b3fa33abfc3cb384eb0"
# Immutable type2 runtime release (appimagetool otherwise downloads 'continuous').
APPIMAGE_RUNTIME_URL="https://github.com/AppImage/type2-runtime/releases/download/20251108/runtime-x86_64"
APPIMAGE_RUNTIME_SHA256="2fca8b443c92510f1483a883f60061ad09b46b978b2631c807cd873a47ec260d"

# Debian bookworm jpegtran + libjpeg-turbo build (max GLIBC_2.34, reproducible).
JPEGTRAN_DEB_URL="https://deb.debian.org/debian/pool/main/libj/libjpeg-turbo/libjpeg-turbo-progs_2.1.5-2_amd64.deb"
JPEGTRAN_DEB_SHA256="6a4a7c3923a7a0266809d33c8faa6fb15ff4915cba410d630b3c3e2e0cd1d2d7"
JPEGTRAN_BIN_SHA256="dfc72351bc55cad9b1bbab215f433ee4192f4408e135510847d6c59a95c916a3"
LIBJPEG_DEB_URL="https://deb.debian.org/debian/pool/main/libj/libjpeg-turbo/libjpeg62-turbo_2.1.5-2_amd64.deb"
LIBJPEG_DEB_SHA256="95ec30140789a342add8f8371ed018924de51b539056522b66f207b25cba9cad"
LIBJPEG_SO_SHA256="dad87949ccad2be7e40a02986306087fdcfb35ccaadd59aea923a3f96d290eec"

check_sha256() {
    local expected="$1" file="$2"
    local actual
    actual="$(sha256sum "$file" | awk '{print $1}')"
    if [ "$actual" != "$expected" ]; then
        echo "SHA256 mismatch for $file" >&2
        echo "  expected: $expected" >&2
        echo "  actual:   $actual" >&2
        return 1
    fi
}

extract_deb_file() {
    local deb="$1" member="$2" out="$3"
    local tmp
    tmp="$(mktemp -d)"
    TMP_DEB="$tmp"
    (
        cd "$tmp"
        ar x "$deb"
        data_member="$(ar t "$deb" | awk '/^data\.tar\./{print; exit}')"
        tar --no-same-owner --no-same-permissions --warning=no-unknown-keyword -xf "$data_member" "./${member}"
    )
    cp "$tmp/${member}" "$out"
    rm -rf "$tmp"
    TMP_DEB=""
}

write_ffmpeg_readme() {
    cat > "$1" <<EOF
FFmpeg/FFprobe shared-library GPLv3 build
Archive: ${FFMPEG_URL}
Archive SHA-256: ${FFMPEG_ARCHIVE_SHA256}
Binary version: n9.1-60-g6e8d120833 (release/9.1 branch, built 2026-12-25)
Corresponding source: ${FFMPEG_SOURCE_URL}
Corresponding source SHA-256: ${FFMPEG_SOURCE_SHA256}
Build provider: https://github.com/FFmpeg-Builds/FFmpeg-Builds (tag ${FFMPEG_TAG})
EOF
}

if [ "$VERIFY_ONLY" = "0" ] && { [ ! -x "$VENDOR/ffmpeg/bin/ffmpeg" ] || [ ! -x "$VENDOR/ffmpeg/bin/ffprobe" ]; }; then
    echo "Downloading pinned FFmpeg-Builds GPLv3 shared-library archive..."
    ARCHIVE="$VENDOR/ffmpeg-release-shared.tar.xz"
    curl -fL --retry 3 -o "$ARCHIVE" "$FFMPEG_URL"
    check_sha256 "$FFMPEG_ARCHIVE_SHA256" "$ARCHIVE"
    TMP_FF="$(mktemp -d)"
    tar --no-same-owner --no-same-permissions --warning=no-unknown-keyword -xJf "$ARCHIVE" -C "$TMP_FF" --strip-components=1
    rm -rf "$VENDOR/ffmpeg"
    mkdir -p "$VENDOR/ffmpeg/bin" "$VENDOR/ffmpeg/lib"
    cp "$TMP_FF/bin/ffmpeg" "$TMP_FF/bin/ffprobe" "$VENDOR/ffmpeg/bin/"
    while read -r soname expected; do
        [ -n "$soname" ] || continue
        cp -L "$TMP_FF/lib/$soname" "$VENDOR/ffmpeg/lib/$soname"
    done <<< "$FFMPEG_LIB_SHA256_LINES"
    cp "$TMP_FF/LICENSE.txt" "$VENDOR/ffmpeg/GPLv3.txt"
    write_ffmpeg_readme "$VENDOR/ffmpeg/readme.txt"
    rm -rf "$TMP_FF" "$ARCHIVE"
    TMP_FF=""
else
    echo "FFmpeg/FFprobe shared build already present; verifying hashes..."
fi
check_sha256 "$FFMPEG_BIN_SHA256" "$VENDOR/ffmpeg/bin/ffmpeg"
check_sha256 "$FFPROBE_BIN_SHA256" "$VENDOR/ffmpeg/bin/ffprobe"
while read -r soname expected; do
    [ -n "$soname" ] || continue
    check_sha256 "$expected" "$VENDOR/ffmpeg/lib/$soname"
done <<< "$FFMPEG_LIB_SHA256_LINES"
check_sha256 "$FFMPEG_GPLV3_SHA256" "$VENDOR/ffmpeg/GPLv3.txt"
if [ "$VERIFY_ONLY" = "0" ]; then
    write_ffmpeg_readme "$VENDOR/ffmpeg/readme.txt"
fi
check_sha256 "$FFMPEG_README_SHA256" "$VENDOR/ffmpeg/readme.txt"

if [ "$VERIFY_ONLY" = "0" ] && [ ! -x "$VENDOR/appimagetool-x86_64.AppImage" ]; then
    echo "Downloading appimagetool 1.9.1 (pinned SHA256)..."
    curl -fL --retry 3 -o "$VENDOR/appimagetool-x86_64.AppImage" "$APPIMAGETOOL_URL"
    chmod +x "$VENDOR/appimagetool-x86_64.AppImage"
else
    echo "appimagetool already present; verifying hash..."
fi
check_sha256 "$APPIMAGETOOL_SHA256" "$VENDOR/appimagetool-x86_64.AppImage"

if [ "$VERIFY_ONLY" = "0" ] && [ ! -f "$VENDOR/runtime-x86_64" ]; then
    echo "Downloading pinned AppImage type2 runtime..."
    curl -fL --retry 3 -o "$VENDOR/runtime-x86_64" "$APPIMAGE_RUNTIME_URL"
else
    echo "AppImage runtime already present; verifying hash..."
fi
check_sha256 "$APPIMAGE_RUNTIME_SHA256" "$VENDOR/runtime-x86_64"

if [ "$VERIFY_ONLY" = "0" ] && { [ ! -x "$VENDOR/jpegtran" ] || [ ! -f "$VENDOR/libjpeg.so.62" ]; }; then
    echo "Downloading pinned Debian jpegtran + libjpeg-turbo..."
    TMP_JP="$(mktemp -d)"
    curl -fL --retry 3 -o "$TMP_JP/progs.deb" "$JPEGTRAN_DEB_URL"
    check_sha256 "$JPEGTRAN_DEB_SHA256" "$TMP_JP/progs.deb"
    curl -fL --retry 3 -o "$TMP_JP/lib.deb" "$LIBJPEG_DEB_URL"
    check_sha256 "$LIBJPEG_DEB_SHA256" "$TMP_JP/lib.deb"
    extract_deb_file "$TMP_JP/progs.deb" "usr/bin/jpegtran" "$VENDOR/jpegtran"
    extract_deb_file "$TMP_JP/lib.deb" "usr/lib/x86_64-linux-gnu/libjpeg.so.62.3.0" "$VENDOR/libjpeg.so.62"
    chmod +x "$VENDOR/jpegtran"
    rm -rf "$TMP_JP"
    TMP_JP=""
else
    echo "jpegtran/libjpeg already present; verifying hashes..."
fi
check_sha256 "$JPEGTRAN_BIN_SHA256" "$VENDOR/jpegtran"
check_sha256 "$LIBJPEG_SO_SHA256" "$VENDOR/libjpeg.so.62"

echo "Vendor tools are ready and verified in $VENDOR"
