# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for TraceWiper (one-dir build, wrapped into an AppImage)."""

import os
from pathlib import Path

ROOT = Path(SPECPATH).resolve().parent
FFMPEG_DIR = ROOT / "vendor" / "ffmpeg"
FFMPEG = FFMPEG_DIR / "bin" / "ffmpeg"
FFPROBE = FFMPEG_DIR / "bin" / "ffprobe"
FFMPEG_LIBS = sorted((FFMPEG_DIR / "lib").glob("lib*.so.*")) if (FFMPEG_DIR / "lib").is_dir() else []
JPEGTRAN = ROOT / "vendor" / "jpegtran"
LIBJPEGS = [p for p in (ROOT / "vendor" / "libjpeg.so.62", ROOT / "vendor" / "libjpeg.so.8") if p.is_file()]

binaries = [
    (str(FFMPEG), "bin"),
    (str(FFPROBE), "bin"),
] + [(str(lib), "lib") for lib in FFMPEG_LIBS]
if JPEGTRAN.is_file() and LIBJPEGS:
    # Bundle libjpeg under its SONAME so the loader finds it for jpegtran.
    binaries += [(str(JPEGTRAN), "bin")] + [(str(lib), "bin") for lib in LIBJPEGS]

datas = [
    (str(ROOT / "src" / "tracewiper" / "resources"), "resources"),
    (str(ROOT / "LICENSE"), "licenses"),
    (str(ROOT / "THIRD_PARTY_NOTICES.md"), "licenses"),
    (str(ROOT / "packaging" / "licenses"), "licenses"),
    (str(ROOT / "vendor" / "ffmpeg" / "GPLv3.txt"), "licenses"),
    (str(ROOT / "vendor" / "ffmpeg" / "readme.txt"), "licenses"),
]

a = Analysis(
    [str(ROOT / "app.py")],
    pathex=[str(ROOT / "src")],
    binaries=binaries,
    datas=datas,
    hiddenimports=["pillow_heif", "rawpy", "tifffile", "numpy"],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "tkinter",
        "PySide6.QtWebEngineCore",
        "PySide6.QtWebEngineWidgets",
        "PySide6.QtQml",
        "PySide6.QtQuick",
        "PySide6.QtQuickWidgets",
        "PySide6.QtMultimedia",
        "PySide6.QtMultimediaWidgets",
        "PySide6.Qt3DCore",
        "psutil",
        "yaml",
    ],
    noarchive=False,
    optimize=0,
)

# Keep only Qt plugins TraceWiper actually uses. In particular, drop KDE/GNOME
# platform themes and extra image plugins: they pull in large desktop stacks
# (GTK, Breeze icons, AVIF/JPEG-XL codecs) that this Qt Widgets app never loads.
_DROP_PLUGIN_DIRS = (
    "platformthemes/",
    "styles/",
    "networkinformation/",
    "tls/",
    "generic/",
    "egldeviceintegrations/",
    "iconengines/",
)
_KEEP_IMAGE_PLUGINS = {
    "imageformats/libqjpeg.so",
    "imageformats/libqgif.so",
    "imageformats/libqico.so",
    "imageformats/libqsvg.so",
}
_KEEP_PLATFORMS = {
    "platforms/libqxcb.so",
    "platforms/libqwayland.so",
    "platforms/libqoffscreen.so",
    "platforms/libqminimal.so",
}
_DROP_PLUGIN_FILES = {
    "platforminputcontexts/libqtvirtualkeyboardplugin.so",
}
_DROP_LIB_PREFIXES = (
    "libKF6",
    "libgtk-",
    "libgdk-",
    "libatk",
    "libatspi",
    "libcanberra",
    "libcloudproviders",
    "libepoxy",
    "libgudev",
    "libQt6Quick",
    "libQt6Qml",
    "libQt6VirtualKeyboard",
    "libQt6WebEngine",
    "libQt6Pdf",
    "libQt6Network",
    "QtWebEngineProcess",
    "QtWebEngine",
    "QtPdf",
    "QtNetwork.abi3.so",
)


def _keep_qt_file(dest: str) -> bool:
    marker = "PySide6/Qt/plugins/"
    if marker in dest:
        rel = dest.split(marker, 1)[1]
        if rel.startswith(_DROP_PLUGIN_DIRS) or rel in _DROP_PLUGIN_FILES:
            return False
        if rel.startswith("imageformats/"):
            return rel in _KEEP_IMAGE_PLUGINS
        if rel.startswith("platforms/"):
            return rel in _KEEP_PLATFORMS
    basename = dest.rsplit("/", 1)[-1]
    if basename.startswith(_DROP_LIB_PREFIXES):
        return False
    return True


_PORTABLE_ROOTS = [
    os.path.realpath(ROOT / ".venv-portable"),
    os.path.realpath(ROOT / ".python-portable"),
    os.path.realpath(ROOT / "vendor"),
]
_FFMPEG_LIB_NAMES = {lib.name for lib in FFMPEG_LIBS}


def _keep_runtime_binary(entry) -> bool:
    """Keep only binaries from the pinned portable env and vendor directory.

    Host system libraries (X11/Wayland/GLib/fontconfig/OpenSSL/etc.) are
    intentionally not bundled: pulling them from the build host leaks that
    host's newer GLIBC requirements into the AppImage. They are provided by the
    target distribution as normal for Linux desktop applications.
    """
    dest = entry[0].replace("\\", "/")
    basename = dest.rsplit("/", 1)[-1]
    # PyInstaller's dependency walk also copies FFmpeg's shared libraries to the
    # bundle root; keep only our explicit copies under lib/ (used by RPATH
    # $ORIGIN/../lib) so the 200 MB of FFmpeg libs are not duplicated.
    if basename in _FFMPEG_LIB_NAMES and not dest.startswith("lib/"):
        return False
    src = os.path.realpath(entry[1])
    for root in _PORTABLE_ROOTS:
        if src == root or src.startswith(root + os.sep):
            return True
    # Allowlist: only binaries from the pinned portable env/vendor are kept.
    return False


a.binaries = [
    entry
    for entry in a.binaries
    if _keep_qt_file(entry[0]) and _keep_runtime_binary(entry)
]
a.datas = [entry for entry in a.datas if _keep_qt_file(entry[0])]

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="tracewiper",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ROOT / "assets" / "tracewiper.png"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="tracewiper",
)
