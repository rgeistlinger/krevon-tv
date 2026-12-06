#!/bin/bash
# build-python.sh — the Python inside Krevon Server.app, for one
# architecture (2026-12-02: an Apple silicon app and an Intel app).
#
#   Server/build-python.sh arm64|x86_64     → Server/build/<arch>/python
#   (or KREVON_ARCH=arm64|x86_64)
#
# A relocatable CPython (python-build-standalone, the version below) with
# the server's packages: the Docker image's, pinned by the server code's
# install/constraints-headless.txt, plus install/requirements-native.txt,
# what pgsrip needs (picture subtitles), and Whisper transcripts
# (install/requirements-transcripts.txt, on the CPU), and OpenCV's module
# for pgsrip (build-tesseract.sh cv2). Every native file is that
# architecture only (the check fails otherwise).
#
# The x86_64 Python installs under Rosetta. Wheels where there are any
# (--prefer-binary); a package published only as source (pysrt, pure
# Python) is built, and the build names each one. The tarballs are checked
# against the release's SHA256SUMS and kept in ../mac-server-sources.
set -euo pipefail

ARCH="${1:-${KREVON_ARCH:-}}"
case "$ARCH" in
    arm64) PBS_ARCH=aarch64 ;;
    x86_64) PBS_ARCH=x86_64 ;;
    *) echo "usage: $0 arm64|x86_64" >&2; exit 2 ;;
esac

PY_VERSION="3.12.16"
PBS_RELEASE="20261124"
BASE="https://github.com/astral-sh/python-build-standalone/releases/download/$PBS_RELEASE"

HERE="$(cd "$(dirname "$0")" && pwd)"
source "$HERE/code-repo.sh"
SOURCES="${KREVON_SERVER_SOURCES:-$HERE/../../mac-server-sources}"
WORK="${KREVON_PYTHON_WORK:-$HERE/build/$ARCH/python-work}"
OUT="${KREVON_PYTHON_OUT:-$HERE/build/$ARCH/python}"
export MACOSX_DEPLOYMENT_TARGET=15.0
py() { arch -"$ARCH" "$WORK/python/bin/python3" "$@"; }

mkdir -p "$SOURCES" "$WORK"

echo "==> [python] CPython $PY_VERSION ($PBS_RELEASE, $ARCH)"
[ -f "$SOURCES/SHA256SUMS-$PBS_RELEASE" ] || \
    curl -fsSL "$BASE/SHA256SUMS" -o "$SOURCES/SHA256SUMS-$PBS_RELEASE"
tgz="cpython-$PY_VERSION+$PBS_RELEASE-$PBS_ARCH-apple-darwin-install_only.tar.gz"
[ -f "$SOURCES/$tgz" ] || curl -fsSL "$BASE/$tgz" -o "$SOURCES/$tgz"
want="$(grep " $tgz\$" "$SOURCES/SHA256SUMS-$PBS_RELEASE" | cut -d' ' -f1)"
got="$(shasum -a 256 "$SOURCES/$tgz" | cut -d' ' -f1)"
[ -n "$want" ] && [ "$want" = "$got" ] || { echo "checksum mismatch: $tgz" >&2; exit 1; }
rm -rf "$WORK/python"
tar -xzf "$SOURCES/$tgz" -C "$WORK"

echo "==> [python] the server's packages"
# pgsrip reads picture subtitles (krevon/subtitle_ocr.py) with the app's
# own tesseract (build-tesseract.sh). It asks for opencv-python, a 100 MB
# wheel of video and image codecs; the app takes the same OpenCV built
# with only what pgsrip uses (build-tesseract.sh cv2, 13 MB), so pgsrip
# goes in without its dependencies and the others are listed here,
# pinned by the constraints.
CONSTRAINTS="$REPO/install/constraints-headless.txt"
if [ "$ARCH" = x86_64 ]; then
    # Whisper's voice-activity filter runs on ONNX Runtime, whose releases
    # after 1.23.2 have no Intel Mac wheel: the Intel app holds it there.
    # The Apple silicon app and the Docker image keep the repo's pin.
    sed "s/^onnxruntime==.*/onnxruntime==1.23.2/" "$CONSTRAINTS" > "$WORK/constraints.txt"
    grep -qx "onnxruntime==1.23.2" "$WORK/constraints.txt" || {
        echo "ERROR: no onnxruntime pin in $CONSTRAINTS to hold" >&2; exit 1; }
    CONSTRAINTS="$WORK/constraints.txt"
fi
grep -v '^pgsrip' "$REPO/install/requirements-headless.txt" > "$WORK/requirements-headless.txt"
cat > "$WORK/requirements-ocr.txt" <<OCR
babelfish
cleanit
click
numpy
pysrt
pytesseract
trakit
setuptools
OCR
PIP=(-m pip install --no-cache-dir --disable-pip-version-check --no-warn-script-location
     --prefer-binary)
py "${PIP[@]}" -r "$WORK/requirements-headless.txt" -r "$WORK/requirements-ocr.txt" \
    -r "$REPO/install/requirements-transcripts.txt" -c "$CONSTRAINTS" \
    -r "$REPO/install/requirements-native.txt" > "$WORK/pip.log" 2>&1 || {
    tail -20 "$WORK/pip.log" >&2; exit 1; }
py "${PIP[@]}" --no-deps -c "$CONSTRAINTS" pgsrip >> "$WORK/pip.log" 2>&1 || {
    tail -20 "$WORK/pip.log" >&2; exit 1; }
grep -h "Building wheel for" "$WORK/pip.log" | sed 's/ (pyproject.toml).*//' | sort -u | sed 's/^/    built from source: /' || true

echo "==> [python] OpenCV for pgsrip (build-tesseract.sh cv2)"
KREVON_ARCH="$ARCH" "$HERE/build-tesseract.sh" cv2 "$WORK/python/bin/python3"
TESS_SET="$(awk '$1 == "set" { print $2; exit }' "$HERE/tesseract-versions.txt")"
TESS_ROOT="${KREVON_TESSERACT_ROOT:-$HERE/../../mac-server-tools/$TESS_SET}"
SP="$WORK/python/lib/python3.12/site-packages"
rm -rf "$SP/cv2"
cp -R "$TESS_ROOT/$ARCH/cv2/prefix/python/cv2" "$SP/cv2"

echo "==> [python] trim (tests, IDLE, Tk, caches, ONNX Runtime's model tools)"
lib="$WORK/python/lib/python3.12"
rm -rf "$lib/test" "$lib/idlelib" "$lib/tkinter" "$lib/turtledemo" \
       "$lib/lib2to3/tests" "$lib/ensurepip"
rm -f "$lib"/lib-dynload/_tkinter*.so
rm -rf "$WORK/python/lib"/tcl* "$WORK/python/lib"/tk* \
       "$WORK/python/lib"/itcl* "$WORK/python/lib"/thread*
# sympy and mpmath: ONNX Runtime names them, but only its model tools
# (onnxruntime/tools/symbolic_shape_infer.py) import them; inference
# (Whisper's voice-activity filter) doesn't.
py -m pip uninstall -y -q sympy mpmath >> "$WORK/pip.log" 2>&1
find "$WORK/python" -name '__pycache__' -prune -exec rm -rf {} +

rm -rf "$OUT"; mkdir -p "$(dirname "$OUT")"
mv "$WORK/python" "$OUT"

echo "==> [python] check"
# Every native file is this architecture only (a wheel's universal file
# is thinned to it; anything else fails).
bad=0
while IFS= read -r -d '' f; do
    if file -b "$f" | grep -q "Mach-O"; then
        archs="$(lipo -archs "$f" 2>/dev/null || true)"
        [ "$archs" = "$ARCH" ] && continue
        case " $archs " in
            *" $ARCH "*) lipo "$f" -thin "$ARCH" -output "$f.thin" && mv "$f.thin" "$f" ;;
            *) echo "no $ARCH: ${f#$OUT/} ($archs)"; bad=1 ;;
        esac
    fi
done < <(find "$OUT" -type f -print0)
[ "$bad" = 0 ] || exit 1
arch -"$ARCH" "$OUT/bin/python3" -c "
import io, fastapi, uvicorn, zeroconf, psutil, cv2, pytesseract, faster_whisper, ctranslate2, av, onnxruntime
from pgsrip import pgsrip, Sup, Options
from PIL import Image
Image.new('L', (8, 8)).save(io.BytesIO(), 'PNG')
print('$ARCH ok')"
du -sh "$OUT"
echo "==> done: $OUT"
