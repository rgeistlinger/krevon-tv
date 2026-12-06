#!/bin/bash
# mpv-build.sh — the mpv that Krevon for Windows carries (2026-12-03): the
# server app's mpv.exe (Live TV) and the player's libmpv-2.dll, both from
# one build of mpv at MPV_TAG, linked against Krevon's own FFmpeg
# (ffmpeg-build.sh) and, statically, against the libraries BtbN's recipe
# builds into the same image (libass, libplacebo, shaderc, SPIRV-Cross, the
# Vulkan loader, lcms2, zimg, Rubber Band, SDL2, libcurl and what they
# need). So every piece is at a pinned commit, and collect-sources.sh can
# collect its source. No Lua, no JavaScript, no DVD or CD reading.
#
#   windows/server/mpv-build.sh <ffmpeg zip> <out folder>
#
# Runs on the Linux machine where ffmpeg-build.sh ran (it uses that build's
# Docker image). Writes <out>/mpv-<version>-win64-krevon.zip: mpv.exe,
# mpv.com, libmpv-2.dll, the libmpv headers and import library, and mpv's
# licence files. Both need the FFmpeg DLLs beside them.
set -euo pipefail

MPV_TAG="v0.42.0"
MPV_COMMIT="b0841e8c4d156b8403dc1876c4cbd9011eb583f3"
IMAGE="local/krevon/ffmpeg-builds/win64-gpl-shared-9.1:latest"   # ffmpeg-build.sh's
# mpv's build options. Read by collect-sources.sh too (it records them).
MPV_OPTIONS=(
    -Dprefer_static=true -Ddefault_library=shared
    -Dlibmpv=true -Dcplayer=true
    -Dlua=disabled -Djavascript=disabled -Duchardet=disabled -Dlibarchive=disabled
    -Ddvdnav=disabled -Dcdda=disabled -Dlibbluray=disabled -Dvapoursynth=disabled
    -Dmanpage-build=disabled -Dhtml-build=disabled -Dpdf-build=disabled
    -Dgl=enabled -Dd3d11=enabled -Dvulkan=enabled -Dshaderc=enabled -Dspirv-cross=enabled
    -Drubberband=enabled -Dzimg=enabled -Dlcms2=enabled -Dzlib=enabled
)

# Sourced (by collect-sources.sh): only the pins.
[[ "${BASH_SOURCE[0]}" != "$0" ]] && return 0

ZIP="$(cd "$(dirname "${1:?usage: mpv-build.sh <ffmpeg zip> <out folder>}")" && pwd)/$(basename "$1")"
OUT="$(mkdir -p "${2:?usage: mpv-build.sh <ffmpeg zip> <out folder>}" && cd "$2" && pwd)"
WORK="${KREVON_MPV_WORK:-$HOME/krevon-mpv-build}"
mkdir -p "$WORK"; cd "$WORK"
rm -rf ff out stage
mkdir ff && ( cd ff && unzip -q "$ZIP" && mv ffmpeg-*/* . && rmdir ffmpeg-* )
if [ ! -d mpv ] || [ "$(git -C mpv rev-parse HEAD)" != "$MPV_COMMIT" ]; then
    rm -rf mpv
    git clone -q --depth 1 --branch "$MPV_TAG" https://github.com/mpv-player/mpv.git mpv
fi
[ "$(git -C mpv rev-parse HEAD)" = "$MPV_COMMIT" ] || { echo "$MPV_TAG is not $MPV_COMMIT" >&2; exit 1; }
rm -rf mpv/build

cat > build-in.sh <<EOF
set -e
cd /work/mpv
export PKG_CONFIG_LIBDIR=/work/ff/lib/pkgconfig:/opt/ffbuild/lib/pkgconfig:/opt/ffbuild/share/pkgconfig
meson setup build --cross-file=/cross.meson --prefix=/work/out --buildtype=release ${MPV_OPTIONS[*]}
ninja -C build -j\$(nproc)
meson install -C build --strip
EOF
docker run --rm -u "$(id -u):$(id -g)" -v "$WORK":/work "$IMAGE" bash /work/build-in.sh

# Only system DLLs and FFmpeg's may be imported: anything else would have
# to ship (and have its source collected) too.
bad="$(docker run --rm -v "$WORK":/work "$IMAGE" bash -c \
    'for f in /work/out/bin/mpv.exe /work/out/bin/libmpv-2.dll; do x86_64-w64-mingw32-objdump -p $f | sed -n "s/.*DLL Name: //p"; done' \
    | sort -u | grep -viE '^(api-ms-win-|avcodec-|avdevice-|avfilter-|avformat-|avutil-|swresample-|swscale-)' \
    | grep -viE '^(advapi32|avrt|crypt32|gdi32|imm32|iphlpapi|kernel32|normaliz|opengl32|rpcrt4|shcore|shell32|shlwapi|secur32|user32|usp10|uxtheme|version|ws2_32|bcrypt|dwmapi|ntdll|ole32|d3d11|dxgi|d3dcompiler_47|winmm|ksuser|mfplat|comdlg32|oleaut32|setupapi|hid|dbghelp|psapi|wintrust|mf|mfreadwrite|mfuuid|propsys|winhttp)\.dll$' || true)"
[ -z "$bad" ] || { echo "mpv imports DLLs that would not ship: $bad" >&2; exit 1; }

version="${MPV_TAG#v}"
name="mpv-$version-win64-krevon"
mkdir -p "stage/$name"
cp out/bin/mpv.exe out/bin/mpv.com out/bin/libmpv-2.dll "stage/$name/"
cp -r out/include "stage/$name/"
cp out/lib/libmpv.dll.a "stage/$name/" 2>/dev/null || true
cp mpv/LICENSE.GPL mpv/Copyright "stage/$name/"
( cd stage && rm -f "$OUT/$name.zip" && zip -q -r -9 "$OUT/$name.zip" "$name" )
( cd "$OUT" && sha256sum "$name.zip" )
