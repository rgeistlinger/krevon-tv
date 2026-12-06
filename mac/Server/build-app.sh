#!/bin/bash
# build-app.sh — put Krevon Server.app together, for one architecture.
#
#   Server/build-app.sh --arch arm64|x86_64 [--dev] [--version X.Y.Z] [--build N]
#   (or KREVON_ARCH=arm64|x86_64)
#
# Two apps (2026-12-02): one for Apple silicon (arm64 only) and
# one for Intel Macs (x86_64 only), each with everything built in —
# picture subtitles and Whisper transcripts too. Every Mach-O file in an
# app is that architecture only: the build stops otherwise (an app with
# Intel code on Apple silicon needs Rosetta, which goes away in macOS 28).
# The Intel app says LSRequiresNativeExecution, so on Apple silicon it
# refuses to start under Rosetta instead of running slowly there.
#
# What goes in (Contents/Resources):
#   krevon/   the server's code, as the Docker image has it: the tracked
#             files of the server code checkout (code-repo.sh, at
#             KREVON_CODE_REF, default HEAD) without what .dockerignore
#             leaves out of the image (tests, docs, the starter pack...)
#   python/   that architecture's Python with the server's packages
#             (PYTHON_RUNTIME, default build/<arch>/python, made by
#             build-python.sh)
#   tools/    ffmpeg, ffprobe, mpv... (TOOLS_DIR, default build/<arch>/tools,
#             made by build-tools.sh), tools/pango/, the printed Guide's text
#             layout (PANGO_DIR, default build/<arch>/pango, build-pango.sh),
#             and tesseract with its English model, for picture subtitles
#             (TESSERACT_DIR, default build/<arch>/tesseract,
#             build-tesseract.sh)
#
# --dev leaves python/ and tools/ out and signs ad hoc: for trying the
# app with KREVON_SERVER_PYTHON / KREVON_SERVER_CODE set, e.g.
#   open --env KREVON_SERVER_PYTHON=... --env KREVON_SERVER_CODE=... \
#        "Server/build/arm64/Krevon Server.app"
# Without --dev every Mach-O file is signed with the Developer ID and
# the hardened runtime (SIGN_IDENTITY), ready for notarization; the Intel
# app's Python with Python.entitlements as well.
#
# Output: Server/build/<arch>/Krevon Server.app (KREVON_APP_OUT overrides
# the folder)
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
source "$HERE/code-repo.sh"
REF="${KREVON_CODE_REF:-HEAD}"
ARCH="${KREVON_ARCH:-}"
DEV=0
VERSION="1.0.0"
BUILD="1"
SIGN_IDENTITY="${SIGN_IDENTITY:-Developer ID Application}"

while [ $# -gt 0 ]; do
    case "$1" in
        --arch) ARCH="$2"; shift ;;
        --dev) DEV=1 ;;
        --version) VERSION="$2"; shift ;;
        --build) BUILD="$2"; shift ;;
        *) echo "unknown option: $1" >&2; exit 2 ;;
    esac
    shift
done
case "$ARCH" in
    arm64|x86_64) ;;
    *) echo "usage: $0 --arch arm64|x86_64 [--dev] [--version X.Y.Z] [--build N]" >&2; exit 2 ;;
esac
OUT="${KREVON_APP_OUT:-$HERE/build/$ARCH}"   # where the app is made
APP="$OUT/Krevon Server.app"

echo "==> [app] Swift ($ARCH, release)"
cd "$HERE"
mkdir -p "$OUT"
# For macOS 15 (as the player): a plain swift build takes this Mac's own
# macOS as the minimum.
SP=(-c release --triple "$ARCH-apple-macosx15.0" --scratch-path "$HERE/.build/$ARCH")
swift build "${SP[@]}" > "$OUT/swift-$ARCH.log" 2>&1 || {
    cat "$OUT/swift-$ARCH.log" >&2; exit 1; }
if grep -qE "warning:|error:" "$OUT/swift-$ARCH.log"; then
    grep -E "warning:|error:" "$OUT/swift-$ARCH.log" >&2
    echo "the Swift build has warnings (zero is the rule)" >&2; exit 1
fi
BIN="$(swift build "${SP[@]}" --show-bin-path)/KrevonServer"

echo "==> [app] bundle"
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cp "$BIN" "$APP/Contents/MacOS/Krevon Server"
sed -e "s/__VERSION__/$VERSION/" -e "s/__BUILD__/$BUILD/" "$HERE/Info.plist" > "$APP/Contents/Info.plist"
if [ "$ARCH" = x86_64 ]; then
    # The Intel app on Apple silicon: refuse Rosetta (macOS says the app
    # can't be opened) rather than run every transcription in translation.
    plutil -insert LSRequiresNativeExecution -bool YES "$APP/Contents/Info.plist"
else
    plutil -insert LSArchitecturePriority -json '["arm64"]' "$APP/Contents/Info.plist"
fi
printf 'APPL????' > "$APP/Contents/PkgInfo"

echo "==> [app] server code ($REF of $REPO)"
CODE="$APP/Contents/Resources/krevon"
mkdir -p "$CODE"
git -C "$REPO" archive "$REF" | tar -x -C "$CODE"
# What .dockerignore leaves out of the image, for the tracked files.
( cd "$CODE"
  rm -rf tests docs memory starter-pack catalog confs .github pytest.ini dist packaging windows mac
  find . -name '*.md' ! -name README.md ! -name THIRD_PARTY_NOTICES.md \
       ! -name SECURITY.md ! -name PRIVACY.md ! -name SOURCE.md -delete
  find . -name '__pycache__' -prune -exec rm -rf {} +
)
git -C "$REPO" rev-parse "$REF" > "$CODE/.krevon-commit"

if [ "$DEV" = 0 ]; then
    PYTHON_RUNTIME="${PYTHON_RUNTIME:-$HERE/build/$ARCH/python}"
    TOOLS_DIR="${TOOLS_DIR:-$HERE/build/$ARCH/tools}"
    [ -x "$PYTHON_RUNTIME/bin/python3" ] || {
        echo "ERROR: no Python in $PYTHON_RUNTIME: run build-python.sh $ARCH (or set PYTHON_RUNTIME)" >&2; exit 1; }
    [ -x "$TOOLS_DIR/bin/ffmpeg" ] || {
        echo "ERROR: no tools in $TOOLS_DIR: run build-tools.sh with KREVON_ARCH=$ARCH (or set TOOLS_DIR)" >&2; exit 1; }
    echo "==> [app] Python ($PYTHON_RUNTIME)"
    ditto "$PYTHON_RUNTIME" "$APP/Contents/Resources/python"
    echo "==> [app] tools ($TOOLS_DIR)"
    ditto "$TOOLS_DIR" "$APP/Contents/Resources/tools"
    # The printed Guide's Pango (build-pango.sh), found by krevon/
    # pango_libs.py in tools/pango/lib.
    PANGO_DIR="${PANGO_DIR:-$HERE/build/$ARCH/pango}"
    [ -f "$PANGO_DIR/lib/libpango-1.0.0.dylib" ] || {
        echo "ERROR: no Pango in $PANGO_DIR: run build-pango.sh (or set PANGO_DIR)" >&2; exit 1; }
    echo "==> [app] Pango ($PANGO_DIR)"
    ditto "$PANGO_DIR" "$APP/Contents/Resources/tools/pango"
    # Picture subtitles' tesseract (build-tesseract.sh) beside ffmpeg:
    # bin/tesseract, its libraries in tools/lib, its English model in
    # tools/share/tessdata (TESSDATA_PREFIX, ServerSupervisor.swift).
    TESSERACT_DIR="${TESSERACT_DIR:-$HERE/build/$ARCH/tesseract}"
    [ -x "$TESSERACT_DIR/bin/tesseract" ] && [ -f "$TESSERACT_DIR/share/tessdata/eng.traineddata" ] || {
        echo "ERROR: no tesseract in $TESSERACT_DIR: run build-tesseract.sh (or set TESSERACT_DIR)" >&2; exit 1; }
    echo "==> [app] tesseract ($TESSERACT_DIR)"
    ditto "$TESSERACT_DIR" "$APP/Contents/Resources/tools"
fi

if [ "$DEV" = 0 ]; then
    # Every Mach-O file is this architecture only.
    other=0
    while IFS= read -r -d '' f; do
        if file -b "$f" | grep -q "Mach-O"; then
            archs="$(lipo -archs "$f" 2>/dev/null)"
            [ "$archs" = "$ARCH" ] || { echo "not $ARCH only: ${f#$APP/} ($archs)" >&2; other=1; }
        fi
    done < <(find "$APP/Contents" -type f -print0)
    [ "$other" = 0 ] || { echo "ERROR: Mach-O files that are not $ARCH only (see above)" >&2; exit 1; }
fi

echo "==> [app] sign"
if [ "$DEV" = 1 ]; then
    codesign --force --sign - "$APP"
else
    ENT="$HERE/KrevonServer.entitlements"
    # On Intel the Python executable alone may write machine code at run
    # time (Python.entitlements: oneDNN's JIT under Whisper). Apple
    # silicon doesn't use oneDNN: its Python keeps the plain runtime.
    PY_ENT="$ENT"; [ "$ARCH" = x86_64 ] && PY_ENT="$HERE/Python.entitlements"
    PY_EXE="$APP/Contents/Resources/python/bin/python3.12"
    # Each signature asks Apple's timestamp service for a time; on a slow
    # connection one of hundreds may get no answer ("A timestamp was
    # expected but was not found", 2026-12-03). Try a file up to 4 times.
    sign_one() {  # sign_one <entitlements> <path>
        local i
        for i in 1 2 3 4; do
            codesign --force --timestamp --options runtime --entitlements "$1" \
                --sign "$SIGN_IDENTITY" "$2" && return 0
            [ "$i" = 4 ] || { echo "    (signing again: ${2#$APP/})" >&2; sleep 5; }
        done
        return 1
    }
    # Inside out: every Mach-O file in Resources, then the app.
    find "$APP/Contents/Resources" -type f -print0 | while IFS= read -r -d '' f; do
        if file -b "$f" | grep -q "Mach-O"; then
            e="$ENT"; [ "$f" = "$PY_EXE" ] && e="$PY_ENT"
            sign_one "$e" "$f"
        fi
    done
    sign_one "$ENT" "$APP"
    codesign --verify --strict --deep "$APP"
fi

echo "==> done: $APP"
