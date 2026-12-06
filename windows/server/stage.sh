#!/bin/bash
# stage.sh — everything Krevon Server for Windows is made of, in one folder,
# ready for build.ps1 on a Windows machine (2026-11-30).
#
#   windows/server/stage.sh <out folder> [<git ref>]
#
#   <out>/krevon/   the server's code, as the Docker image has it: the
#                   tracked files at <ref> (default HEAD) without what
#                   .dockerignore leaves out of the image
#   <out>/tools/    ffmpeg.exe, ffprobe.exe and their DLLs, mpv.exe
#   <out>/libs/     MSYS2's DLLs: Pango and what it loads, for WeasyPrint
#                   (the printed Guide); tesseract.exe and what it loads, with
#                   its English model in libs/tessdata/, for picture
#                   subtitles; their licences in libs/licenses/
#   <out>/python.tar.gz   CPython for Windows (build.ps1 unpacks it and
#                   installs the server's packages into it)
#   <out>/krevon_server_app.py, krevon.ico, krevon-server.iss, build.ps1, sign.ps1,
#   requirements-app.txt
#
# Downloads are checked against windows/server/versions.txt and kept in
# KREVON_WIN_SOURCES (default ../win-server-sources). Needs unzip, and a tar that reads .tar.zst (bsdtar, or GNU tar with
# zstd) for MSYS2's Pango packages.
set -euo pipefail
OUT="$1"; REF="${2:-HEAD}"
HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
SOURCES="${KREVON_WIN_SOURCES:-$REPO/../win-server-sources}"
mkdir -p "$SOURCES"
rm -rf "$OUT"; mkdir -p "$OUT/krevon" "$OUT/tools"

fetch() {   # <name> -> path of the checked download
    local name="$1" sha url file got
    read -r sha url < <(awk -v n="$name" '$1 == n { print $2, $3 }' "$HERE/versions.txt")
    file="${url#built:}"; file="$SOURCES/$(basename "${file//%2B/+}")"
    if [ ! -f "$file" ]; then
        # "built:<file>" is made by one of our own scripts, not downloaded.
        case "$url" in
            built:*) echo "missing $file: make it with windows/server/ffmpeg-build.sh or mpv-build.sh (Linux, Docker) and put it there" >&2; exit 1 ;;
            *) curl -fsSL --retry 3 -o "$file" "$url" ;;
        esac
    fi
    got="$(shasum -a 256 "$file" | cut -d' ' -f1)"
    [ "$got" = "$sha" ] || { echo "checksum mismatch: $file" >&2; exit 1; }
    printf '%s\n' "$file"
}

echo "==> [win] server code ($REF)"
git -C "$REPO" archive "$REF" | tar -x -C "$OUT/krevon"
( cd "$OUT/krevon"
  rm -rf tests docs memory starter-pack catalog confs .github pytest.ini dist windows packaging mac
  find . -name '*.md' ! -name README.md ! -name THIRD_PARTY_NOTICES.md \
       ! -name SECURITY.md ! -name PRIVACY.md ! -name SOURCE.md -delete
)
git -C "$REPO" rev-parse "$REF" > "$OUT/krevon/.krevon-commit"

echo "==> [win] tools"
work="$(mktemp -d)"
unzip -q "$(fetch ffmpeg)" -d "$work/ffmpeg"
cp "$work"/ffmpeg/*/bin/*.exe "$work"/ffmpeg/*/bin/*.dll "$OUT/tools/"
rm -f "$OUT/tools/ffplay.exe"
cp "$work"/ffmpeg/*/LICENSE.txt "$OUT/tools/FFmpeg-LICENSE.txt"
unzip -q -j "$(fetch mpv)" '*/mpv.exe' '*/LICENSE.GPL' -d "$work/mpv"
cp "$work/mpv/mpv.exe" "$OUT/tools/"
cp "$work/mpv/LICENSE.GPL" "$OUT/tools/mpv-LICENSE.txt"
rm -rf "$work"
cp "$(fetch python)" "$OUT/python.tar.gz"

echo "==> [win] libs: Pango (the printed Guide) and Tesseract (picture subtitles)"
# One folder, libs\, for MSYS2's DLLs, so the ones both need are shipped
# once. What WeasyPrint loads (pango-1.0, pangoft2-1.0, gobject-2.0,
# harfbuzz, harfbuzz-subset, fontconfig) and every DLL those load in turn,
# worked out from their import tables (2026-12-01). cairo isn't among them.
PANGO_DLLS="libpango-1.0-0.dll libpangoft2-1.0-0.dll libglib-2.0-0.dll
  libgobject-2.0-0.dll libgio-2.0-0.dll libgmodule-2.0-0.dll libharfbuzz-0.dll
  libharfbuzz-subset-0.dll libfontconfig-1.dll libfreetype-6.dll
  libfribidi-0.dll libthai-0.dll libdatrie-1.dll libintl-8.dll libiconv-2.dll
  libffi-8.dll libpcre2-8-0.dll zlib1.dll libz-1.dll libbrotlidec.dll
  libbrotlicommon.dll libbz2-1.dll libpng16-16.dll libgraphite2.dll
  libexpat-1.dll libgcc_s_seh-1.dll libstdc++-6.dll libwinpthread-1.dll"
# tesseract.exe and every DLL it loads, from the import tables the same
# way (2026-12-02); the ones Pango already brings are left out here.
OCR_DLLS="tesseract.exe libtesseract-5.5.dll libleptonica-6.dll
  libarchive-13.dll libb2-1.dll libcrypto-4-x64.dll libssl-4-x64.dll
  libcurl-4.dll libdeflate.dll libgif-7.dll libgomp-1.dll libidn2-0.dll
  libjbig-0.dll libjpeg-8.dll libLerc.dll liblz4.dll liblzma-5.dll
  libnghttp2-14.dll libnghttp3-9.dll libngtcp2-16.dll libngtcp2_crypto_ossl-0.dll
  libopenjp2-7.dll libpsl-5.dll libsharpyuv-0.dll libssh2-1.dll libtiff-6.dll
  libunistring-5.dll libwebp-7.dll libwebpmux-3.dll libzstd.dll"
work="$(mktemp -d)"
mkdir -p "$OUT/libs/licenses" "$OUT/libs/tessdata"
for name in $(awk '$1 ~ /^(pango|ocr):/ { print $1 }' "$HERE/versions.txt"); do
    pkg="${name#*:}"
    mkdir -p "$work/$pkg"
    tar -x -C "$work/$pkg" -f "$(fetch "$name")"
    if [ -d "$work/$pkg/ucrt64/share/licenses" ]; then
        cp -R "$work/$pkg/ucrt64/share/licenses/." "$OUT/libs/licenses/"
    fi
done
# The packages that ship no licence text (giflib, lz4, libidn2): their
# upstream texts, kept beside this script.
cp -R "$HERE/licenses/." "$OUT/libs/licenses/"
for dll in $PANGO_DLLS $OCR_DLLS; do
    found="$(find "$work" -path '*/ucrt64/bin/*' -name "$dll" | head -1)"
    [ -n "$found" ] || { echo "libs: $dll is in none of the packages" >&2; exit 1; }
    cp "$found" "$OUT/libs/"
done
cp "$(fetch tessdata-eng)" "$OUT/libs/tessdata/eng.traineddata"
rm -rf "$work"

echo "==> [win] app, installer and build files"
cp "$HERE/krevon_server_app.py" "$HERE/krevon.ico" "$HERE/krevon-server.iss" "$HERE/build.ps1" "$OUT/"
cp "$HERE/../sign.ps1" "$OUT/"
# The server's packages for the app: the Docker image's, pinned, plus the
# server apps' own, plus Qt for the tray. pgsrip (picture subtitles) asks
# for opencv-python; the app takes OpenCV's headless build instead (no GUI
# parts), so pgsrip's own dependencies are listed here and build.ps1
# installs pgsrip itself without them (requirements-nodeps.txt).
{ grep -v '^pgsrip' "$REPO/install/requirements-headless.txt"
  cat "$REPO/install/requirements-native.txt"
  grep '^pyside6-essentials==' "$REPO/install/requirements.txt"
  grep '^shiboken6==' "$REPO/install/requirements.txt" || true
  echo "babelfish"; echo "cleanit"; echo "click"; echo "pysrt"
  echo "pytesseract"; echo "trakit"; echo "setuptools>=70.1.0"
  echo "opencv-python-headless==$(awk -F'==' '$1 == "opencv-python" { print $2 }' "$REPO/install/constraints-headless.txt")"
  # Whisper transcripts (faster-whisper on the CPU: no NVIDIA libraries;
  # the model is downloaded into the data folder the first time).
  grep -v '^#' "$REPO/install/requirements-transcripts.txt" | grep -v '^[[:space:]]*$'
} > "$OUT/requirements-app.txt"
grep '^pgsrip==' "$REPO/install/constraints-headless.txt" > "$OUT/requirements-nodeps.txt"
cp "$REPO/install/constraints-headless.txt" "$OUT/constraints.txt"
echo "==> staged: $OUT ($(du -sh "$OUT" | cut -f1))"
