#!/usr/bin/env bash
# Create a reproducible build environment from pinned standalone Python and
# hash-locked requirements. Bundles only manylinux wheels + glibc <= 2.34 libs.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BASE="$ROOT/.python-portable"
VENV="$ROOT/.venv-portable"
PYTHON_URL="https://github.com/astral-sh/python-build-standalone/releases/download/20261215/cpython-3.13.18%2B20261215-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz"
PYTHON_SHA256="ff74eb4cbfedf13968cb04545b4626bbcd1c05bf976f7dbaa625cb5143ef44b7"

TMP=""
cleanup() { [ -n "$TMP" ] && rm -rf "$TMP"; return 0; }
trap cleanup EXIT
if [ ! -x "$BASE/bin/python3.13" ]; then
    echo "Downloading pinned standalone Python 3.13 (glibc 2.17 baseline)..."
    TMP="$(mktemp -d)"
    curl -fL --retry 3 -o "$TMP/python.tar.gz" "$PYTHON_URL"
    actual="$(sha256sum "$TMP/python.tar.gz" | awk '{print $1}')"
    if [ "$actual" != "$PYTHON_SHA256" ]; then
        echo "Python archive SHA256 mismatch (expected $PYTHON_SHA256, got $actual)" >&2
        exit 1
    fi
    rm -rf "$BASE"
    tar --no-same-owner --no-same-permissions --warning=no-unknown-keyword -xzf "$TMP/python.tar.gz" -C "$TMP"
    mv "$TMP/python" "$BASE"
    rm -rf "$TMP"
    TMP=""
fi

if [ ! -x "$VENV/bin/python" ]; then
    "$BASE/bin/python3.13" -m venv "$VENV"
fi
if ! grep -q "pip-compile with Python 3.13" "$ROOT/requirements.lock"; then
    echo "requirements.lock was not generated with Python 3.13" >&2
    exit 1
fi
"$VENV/bin/python" --version
export PIP_DISABLE_PIP_VERSION_CHECK=1
"$VENV/bin/python" -m pip install --quiet --only-binary :all: \
    --index-url https://pypi.org/simple --require-hashes -r "$ROOT/requirements.lock"
"$VENV/bin/python" -c "import PySide6, PIL, rawpy, tifffile, numpy, pillow_heif, PyInstaller; print('Portable build environment ready')"
