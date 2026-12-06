#!/bin/bash
# build-tesseract.sh — the program inside Krevon Server.app that reads
# picture subtitles: Tesseract, with Leptonica and libpng under it, built
# from upstream release archives (Server/tesseract-versions.txt) for one
# architecture (KREVON_ARCH), and its English model.
#
#   Server/build-tesseract.sh [all | fetch | build | stage | check]
#
#   fetch  download what tesseract-versions.txt lists into the sources
#          folder and check each SHA-256
#   build  for KREVON_ARCH build libpng,
#          Leptonica and Tesseract into that architecture's prefix
#   stage  Server/build/<arch>/tesseract: bin/tesseract, the libraries it needs in
#          lib/ (each that architecture only, named @rpath/<name>, the program finding
#          lib/ through @executable_path/../lib, as build-tools.sh's
#          programs do), share/tessdata/ with eng.traineddata and
#          Tesseract's configs; symbols stripped; signed ad hoc
#          (build-app.sh copies it into Contents/Resources/tools beside
#          ffmpeg and signs it for real)
#   check  every file that architecture only, minimum macOS 15.0, no
#          dependency outside the folder but macOS's own; and tesseract
#          reads a picture
#   all    all four (the default)
#   cv2 <python3>
#          OpenCV's Python module for pgsrip, built against that Python
#          (build-python.sh runs it; see build_cv2)
#
# Why (2026-12-02, the Mac server app): picture subtitles (Blu-ray PGS) are
# read into text by pgsrip, which runs tesseract on each subtitle picture
# (krevon/subtitle_ocr.py; the Docker image has Debian's). Tesseract finds
# its model through TESSDATA_PREFIX, which the app's supervisor sets to
# Contents/Resources/tools/share/tessdata (ServerSupervisor.swift): a
# built-in path would break when the app is moved. Tesseract, Leptonica
# and the English model are Apache-2.0 / BSD-2-Clause (Leptonica); libpng
# is under the libpng license; their sources are what
# tesseract-versions.txt lists, with this script.
#
# Sources: ../mac-server-sources/<set>; build: ../mac-server-tools/<set>
# (the "set" line of tesseract-versions.txt). Needs Xcode, cmake, curl and
# python3 on the PATH. The x86_64 half is cross-compiled on an Apple
# Silicon Mac; its check runs under Rosetta.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
VERSIONS="$HERE/tesseract-versions.txt"
MIN_MACOS=15.0
# One app per architecture (2026-12-02: an Apple silicon app and an
# Intel app, no universal files): KREVON_ARCH=arm64|x86_64 builds that one
# and stages it into build/<arch>/tesseract.
ARCH="${KREVON_ARCH:-}"
case "$ARCH" in
    arm64|x86_64) ;;
    *) echo "set KREVON_ARCH=arm64 or KREVON_ARCH=x86_64" >&2; exit 2 ;;
esac
ARCHS="$ARCH"

SET="$(awk '$1 == "set" { print $2; exit }' "$VERSIONS")"
[ -n "$SET" ] || { echo "ERROR: no 'set' line in $VERSIONS" >&2; exit 2; }
BASE="$(cd "$HERE/../.." && pwd)"
SOURCES="${KREVON_TESSERACT_SOURCES:-$BASE/mac-server-sources/$SET}"
ROOT="${KREVON_TESSERACT_ROOT:-$BASE/mac-server-tools/$SET}"
STAGE="${KREVON_TESSERACT_STAGE:-$HERE/build/$ARCH/tesseract}"
prefix_of() { printf '%s\n' "$ROOT/$1/prefix"; }
JOBS="${JOBS:-$(sysctl -n hw.ncpu)}"

say() { printf '==> %s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

# --- the version list -------------------------------------------------

pkg_field() {
    awk -v p="$1" -v f="$2" '$1 == p && $1 != "set" { print $f; exit }' "$VERSIONS"
}
packages() {
    awk '!/^#/ && NF >= 4 && $1 != "set" { print $1 }' "$VERSIONS"
}
file_of() {
    local p="$1" v url ext
    v="$(pkg_field "$p" 2)"; url="$(pkg_field "$p" 4)"
    case "$url" in
        *.tar.xz) ext=tar.xz ;;
        *.tar.gz) ext=tar.gz ;;
        *.traineddata) ext=traineddata ;;
        *) die "unknown download type: $url" ;;
    esac
    printf '%s-%s.%s\n' "$p" "$v" "$ext"
}

# --- fetch ------------------------------------------------------------

fetch() {
    mkdir -p "$SOURCES"
    local p file sha url got
    : > "$SOURCES/SHA256SUMS.new"
    for p in $(packages); do
        file="$(file_of "$p")"; sha="$(pkg_field "$p" 3)"; url="$(pkg_field "$p" 4)"
        if [ ! -f "$SOURCES/$file" ]; then
            say "Downloading $file"
            curl -fL --retry 3 -o "$SOURCES/$file.part" "$url"
            mv "$SOURCES/$file.part" "$SOURCES/$file"
        fi
        got="$(shasum -a 256 "$SOURCES/$file" | cut -d' ' -f1)"
        [ "$got" = "$sha" ] || die "$file: SHA-256 is $got, tesseract-versions.txt says $sha"
        printf '%s  %s\n' "$sha" "$file" >> "$SOURCES/SHA256SUMS.new"
    done
    cp "$HERE/build-tesseract.sh" "$VERSIONS" "$SOURCES/"
    (cd "$SOURCES" && shasum -a 256 build-tesseract.sh tesseract-versions.txt) >> "$SOURCES/SHA256SUMS.new"
    mv "$SOURCES/SHA256SUMS.new" "$SOURCES/SHA256SUMS"
    say "Sources verified in $SOURCES"
}

# --- toolchain --------------------------------------------------------

setup_env() {   # <arch>
    ARCH="$1"
    SRC="$ROOT/$ARCH/src"; BUILD="$ROOT/$ARCH/build"; PREFIX="$(prefix_of "$ARCH")"
    local t
    for t in cmake curl xcrun; do
        command -v "$t" >/dev/null || die "$t not found on the PATH"
    done
    SDK="$(xcrun --sdk macosx --show-sdk-path)"
    export SDKROOT="$SDK"
    export MACOSX_DEPLOYMENT_TARGET="$MIN_MACOS"
    export CC="$(xcrun -f clang)" CXX="$(xcrun -f clang++)"
    unset CFLAGS CXXFLAGS LDFLAGS CPATH C_INCLUDE_PATH CPLUS_INCLUDE_PATH LIBRARY_PATH \
          DYLD_LIBRARY_PATH CMAKE_PREFIX_PATH PKG_CONFIG_PATH || true
    export PKG_CONFIG_LIBDIR="$PREFIX/lib/pkgconfig"
    mkdir -p "$PREFIX/lib/pkgconfig" "$BUILD"
    # One architecture each, named so the packages pick their own code
    # paths (NEON on arm64, AVX/SSE on x86_64) when cross-compiling.
    CMAKE_ARCH=(-DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX="$PREFIX"
                -DCMAKE_PREFIX_PATH="$PREFIX"
                -DCMAKE_OSX_ARCHITECTURES="$ARCH" -DCMAKE_SYSTEM_PROCESSOR="$ARCH"
                -DCMAKE_OSX_DEPLOYMENT_TARGET="$MIN_MACOS" -DCMAKE_OSX_SYSROOT="$SDK"
                -DCMAKE_INSTALL_NAME_DIR='@rpath' -DCMAKE_INSTALL_LIBDIR=lib
                -DCMAKE_IGNORE_PREFIX_PATH="/opt/local;/opt/homebrew;/usr/local"
                -DCMAKE_FIND_FRAMEWORK=LAST -DCMAKE_FIND_APPBUNDLE=NEVER
                -DCMAKE_SHARED_LINKER_FLAGS="-Wl,-headerpad_max_install_names"
                -DCMAKE_EXE_LINKER_FLAGS="-Wl,-headerpad_max_install_names"
                -DBUILD_SHARED_LIBS=ON)
    # CMake keeps the build machine's processor unless it is told this is
    # a cross build (Tesseract then built NEON code for x86_64).
    if [ "$ARCH" != "$(uname -m)" ]; then
        CMAKE_ARCH+=(-DCMAKE_SYSTEM_NAME=Darwin)
    fi
}

unpack() {   # <package> -> source dir on stdout
    local p="$1" dir="$SRC/$1"
    rm -rf "$dir"; mkdir -p "$dir"
    tar -xf "$SOURCES/$(file_of "$p")" -C "$dir" --strip-components=1
    printf '%s\n' "$dir"
}

cmake_build() {   # <package> <cmake -D options...>
    local p="$1"; shift
    local s b="$BUILD/$p"
    s="$(unpack "$p")"
    rm -rf "$b"; mkdir -p "$b"
    say "Building $p $(pkg_field "$p" 2) for $ARCH"
    cmake -S "$s" -B "$b" "${CMAKE_ARCH[@]}" "$@" > "$b.configure.log" 2>&1 || {
        tail -30 "$b.configure.log" >&2; die "$p configure failed"; }
    cmake --build "$b" -j "$JOBS" > "$b.build.log" 2>&1 || { tail -30 "$b.build.log" >&2; die "$p failed to build"; }
    cmake --install "$b" > /dev/null
}

# --- the packages -----------------------------------------------------

build_libpng() {
    cmake_build libpng -DPNG_SHARED=ON -DPNG_STATIC=OFF -DPNG_FRAMEWORK=OFF \
        -DPNG_TESTS=OFF -DPNG_TOOLS=OFF -DPNG_HARDWARE_OPTIMIZATIONS=ON
}

build_leptonica() {
    # PNG (pgsrip hands tesseract PNG pictures) and zlib (macOS's) only.
    # Our libpng by name: CMake's search found a png.h in a framework
    # (Mono's, libpng 1.4) on the build Mac first (2026-12-02).
    cmake_build leptonica -DBUILD_PROG=OFF -DSW_BUILD=OFF \
        -DPNG_PNG_INCLUDE_DIR="$PREFIX/include/libpng16" \
        -DPNG_LIBRARY_RELEASE="$PREFIX/lib/libpng16.dylib" \
        -DENABLE_ZLIB=ON -DENABLE_PNG=ON -DENABLE_GIF=OFF -DENABLE_JPEG=OFF \
        -DENABLE_TIFF=OFF -DENABLE_WEBP=OFF -DENABLE_OPENJPEG=OFF
}

build_tesseract() {
    # The LSTM engine only (tessdata_fast's model is LSTM); no training
    # tools, no ScrollView, no downloads, no archives, no OpenMP.
    # LEPT_TIFF_RESULT: Tesseract's configure runs a test program to see
    # whether Leptonica reads TIFF, which a cross build can't run; this
    # Leptonica has no TIFF (non-zero = none). TESSERACT_DISABLE_DEBUG_FONTS:
    # the font that labels Tesseract's debug PDFs is TIFF data, and
    # without TIFF every run said "Error in pixReadMemTiff" on stderr.
    cmake_build tesseract -DBUILD_TRAINING_TOOLS=OFF -DBUILD_TESTS=OFF \
        -DDISABLED_LEGACY_ENGINE=ON -DGRAPHICS_DISABLED=ON -DOPENMP_BUILD=OFF \
        -DDISABLE_ARCHIVE=ON -DDISABLE_CURL=ON -DDISABLE_TIFF=ON \
        -DENABLE_NATIVE=OFF -DENABLE_LTO=OFF -DENABLE_CCACHE=OFF \
        -DENABLE_PRECOMPILED_HEADERS=OFF -DINSTALL_CONFIGS=ON \
        -DLEPT_TIFF_RESULT=1 -DCMAKE_CXX_FLAGS=-DTESSERACT_DISABLE_DEBUG_FONTS \
        -DLeptonica_DIR="$PREFIX/lib/cmake/leptonica"
}

build_all() {
    [ -f "$SOURCES/SHA256SUMS" ] || die "no sources yet: run '$0 fetch' first"
    local a
    for a in $ARCHS; do
        rm -rf "$(prefix_of "$a")"
        setup_env "$a"
        build_libpng
        build_leptonica
        build_tesseract
        say "Tesseract for $ARCH built in $PREFIX"
    done
}

# --- OpenCV's Python module (for pgsrip) -------------------------------
#
#   KREVON_ARCH=<arch> build-tesseract.sh cv2 <that architecture's python3>
#
# pgsrip turns each subtitle picture into a PNG with cv2 (cvtColor,
# split/merge, putText, imwrite). The PyPI wheel is 200 MB of universal
# app (video I/O, codecs, X11); this is the same OpenCV with only core,
# imgproc and imgcodecs (PNG), linked statically into one module, 13 MB
# an architecture. Built against each architecture's Python (build-
# python.sh's, with numpy installed); the cv2 package for each is left in
# $ROOT/<arch>/cv2/prefix/python/cv2, for build-python.sh to put into
# that Python before it joins the two.
build_cv2() {   # <python3 of KREVON_ARCH>
    [ -f "$SOURCES/SHA256SUMS" ] || die "no sources yet: run '$0 fetch' first"
    local a py="$1" np s b pfx
    for a in $ARCHS; do
        [ -x "$py" ] || die "no $a python at $py"
        setup_env "$a"
        np="$(arch -"$a" "$py" -c 'import numpy; print(numpy.get_include())')"
        s="$(unpack opencv)"; b="$BUILD/opencv"; pfx="$ROOT/$a/cv2/prefix"
        rm -rf "$b" "$pfx"; mkdir -p "$b"
        say "Building OpenCV $(pkg_field opencv 2) (core, imgproc, imgcodecs, python3) for $a"
        cmake -S "$s" -B "$b" "${CMAKE_ARCH[@]}" -DCMAKE_INSTALL_PREFIX="$pfx" \
            -DBUILD_LIST=core,imgproc,imgcodecs,python3 -DBUILD_SHARED_LIBS=OFF \
            -DBUILD_TESTS=OFF -DBUILD_PERF_TESTS=OFF -DBUILD_EXAMPLES=OFF -DBUILD_DOCS=OFF \
            -DBUILD_JAVA=OFF -DBUILD_opencv_apps=OFF -DBUILD_opencv_python3=ON \
            -DPYTHON3_EXECUTABLE="$py" -DPYTHON3_NUMPY_INCLUDE_DIRS="$np" \
            -DOPENCV_PYTHON3_INSTALL_PATH=python -DOPENCV_GENERATE_PKGCONFIG=OFF \
            -DWITH_PNG=ON -DBUILD_PNG=ON -DBUILD_ZLIB=OFF -DWITH_SPNG=OFF -DWITH_JPEG=OFF \
            -DWITH_TIFF=OFF -DWITH_WEBP=OFF -DWITH_OPENJPEG=OFF -DWITH_JASPER=OFF \
            -DWITH_OPENEXR=OFF -DWITH_AVIF=OFF -DWITH_JPEGXL=OFF -DWITH_IMGCODEC_HDR=OFF \
            -DWITH_IMGCODEC_SUNRASTER=OFF -DWITH_IMGCODEC_PXM=OFF -DWITH_IMGCODEC_PFM=OFF \
            -DWITH_IMGCODEC_GIF=OFF -DWITH_FFMPEG=OFF -DWITH_IPP=OFF -DWITH_KLEIDICV=OFF \
            -DWITH_ITT=OFF -DWITH_OPENCL=OFF -DWITH_EIGEN=OFF -DWITH_LAPACK=OFF \
            -DWITH_PROTOBUF=OFF -DWITH_ADE=OFF -DWITH_FLATBUFFERS=OFF -DWITH_OPENVX=OFF \
            -DWITH_CAROTENE=OFF -DWITH_FASTCV=OFF -DWITH_UNIFONT=OFF \
            -DCMAKE_MODULE_LINKER_FLAGS="-Wl,-headerpad_max_install_names -Wl,-no_warn_duplicate_libraries" \
            > "$b.configure.log" 2>&1 || { tail -30 "$b.configure.log" >&2; die "OpenCV configure failed for $a"; }
        grep -qiE "has been downloaded|Downloading|download (failed|succeeded)" "$b.configure.log" && die "OpenCV's configure downloaded something (see $b.configure.log)"
        # The typing stubs (not shipped) refer to modules this build
        # leaves out; their generator says so with a Python warning.
        PYTHONWARNINGS=ignore cmake --build "$b" -j "$JOBS" > "$b.build.log" 2>&1 || {
            tail -30 "$b.build.log" >&2; die "OpenCV failed to build for $a"; }
        cmake --install "$b" > /dev/null
        # Linked statically: nothing to add to the library path.
        printf 'import os\n\nBINARIES_PATHS = [] + BINARIES_PATHS\n' > "$pfx/python/cv2/config.py"
        strip -S -x "$pfx/python/cv2/python-"*/cv2.*.so
        say "cv2 for $a: $pfx/python/cv2"
    done
}

# --- stage ------------------------------------------------------------

prefix_deps() {   # <file> <prefix>
    local dep
    for dep in $(otool -L "$1" | awk 'NR > 1 { print $1 }'); do
        case "$dep" in
            "$2"/lib/*) printf '%s\n' "$dep" ;;
            @rpath/*) printf '%s\n' "$2/lib/${dep#@rpath/}" ;;
        esac
    done
}

# One architecture's copy, ready to bundle (as build-tools.sh does):
# named @rpath/<name>, its dependencies in the prefix @rpath/<name> too;
# no rpaths from the build machine (the program gets
# @executable_path/../lib, a library @loader_path); symbols stripped.
prepare_slice() {   # <source> <prefix> <dest> <kind: lib|bin>
    local src="$1" pfx="$2" f="$3" kind="$4" name dep rp
    name="$(basename "$f")"
    cp -L "$src" "$f"; chmod u+w "$f"
    [ "$kind" = lib ] && install_name_tool -id "@rpath/$name" "$f"
    for dep in $(otool -L "$f" | awk 'NR > 1 { print $1 }'); do
        case "$dep" in
            "$pfx"/lib/*) install_name_tool -change "$dep" "@rpath/$(basename "$dep")" "$f" ;;
        esac
    done
    for rp in $(otool -l "$f" | awk '/cmd LC_RPATH/ { getline; getline; print $2 }'); do
        install_name_tool -delete_rpath "$rp" "$f"
    done
    if [ "$kind" = bin ]; then
        install_name_tool -add_rpath "@executable_path/../lib" "$f"
        strip -u -r "$f" 2>/dev/null || strip -S -x "$f"
    else
        install_name_tool -add_rpath "@loader_path" "$f"
        strip -S -x "$f"
    fi
}

stage() {
    local first="${ARCHS%% *}" pfx
    pfx="$(prefix_of "$first")"
    [ -x "$pfx/bin/tesseract" ] || die "no tesseract in $pfx: run '$0 build' first"
    say "Staging into $STAGE ($ARCHS)"
    rm -rf "$STAGE"; mkdir -p "$STAGE/bin" "$STAGE/lib" "$STAGE/share/tessdata"
    local work="$ROOT/stage-work"; rm -rf "$work"; mkdir -p "$work"
    local queue=("$pfx/bin/tesseract") seen=" " libs=() lib name dep self
    while [ ${#queue[@]} -gt 0 ]; do
        lib="${queue[0]}"; queue=("${queue[@]:1}")
        name="$(basename "$lib")"
        case "$seen" in *" $name "*) continue ;; esac
        seen="$seen$name "
        [ "$name" = tesseract ] || libs+=("$name")
        [ -e "$lib" ] || die "$lib is missing"
        self="$(otool -D "$lib" | sed -n 2p)"
        for dep in $(prefix_deps "$lib" "$pfx"); do
            [ -n "$self" ] && [ "$(basename "$dep")" = "$(basename "$self")" ] && continue
            queue+=("$dep")
        done
    done
    local a slices kind dir
    for name in tesseract "${libs[@]}"; do
        if [ "$name" = tesseract ]; then kind=bin; dir=bin; else kind=lib; dir=lib; fi
        slices=()
        for a in $ARCHS; do
            [ -e "$(prefix_of "$a")/$dir/$name" ] || die "$dir/$name was not built for $a"
            mkdir -p "$work/$a"
            prepare_slice "$(prefix_of "$a")/$dir/$name" "$(prefix_of "$a")" "$work/$a/$name" "$kind"
            slices+=("$work/$a/$name")
        done
        lipo -create "${slices[@]}" -output "$STAGE/$dir/$name"
        codesign --sign - --force "$STAGE/$dir/$name" 2>/dev/null
    done
    rm -rf "$work"
    # The model, and the configs pytesseract asks for by name (tsv, hocr…).
    cp "$SOURCES/$(file_of tessdata)" "$STAGE/share/tessdata/eng.traineddata"
    cp -R "$pfx/share/tessdata/configs" "$pfx/share/tessdata/tessconfigs" "$STAGE/share/tessdata/" 2>/dev/null || true
    say "Staged tesseract, ${#libs[@]} libraries and the English model, $(du -sh "$STAGE" | cut -f1)"
}

# --- check ------------------------------------------------------------

check() {
    local f name bad=0 archs want a minos dep
    [ -x "$STAGE/bin/tesseract" ] || die "nothing staged in $STAGE"
    want="$(printf '%s\n' $ARCHS | sort | tr '\n' ' ')"
    for f in "$STAGE"/bin/* "$STAGE"/lib/*; do
        name="${f#$STAGE/}"
        archs="$(lipo -archs "$f" | tr ' ' '\n' | sort | tr '\n' ' ')"
        [ "$archs" = "$want" ] || { echo "  $name: architectures '$archs', want '$want'"; bad=1; }
        for a in $ARCHS; do
            minos="$(otool -arch "$a" -l "$f" | awk '/cmd LC_BUILD_VERSION/ { b = 1 } b && $1 == "minos" { print $2; exit }')"
            [ "$minos" = "$MIN_MACOS" ] || { echo "  $name ($a): minos '$minos', want $MIN_MACOS"; bad=1; }
            for dep in $(otool -arch "$a" -L "$f" | awk 'NR > 1 { print $1 }'); do
                case "$dep" in
                    @rpath/*) [ -f "$STAGE/lib/${dep#@rpath/}" ] || { echo "  $name ($a): needs $dep, not in lib/"; bad=1; } ;;
                    /usr/lib/*|/System/Library/*) ;;
                    *) echo "  $name ($a): depends on $dep"; bad=1 ;;
                esac
            done
        done
    done
    [ "$bad" = 0 ] || die "the staged files failed the checks above"
    # Each architecture reads a line of text from a picture.
    local tmp out
    tmp="$(mktemp -d)"
    # A line of text in a real font (macOS's Helvetica), drawn by the
    # tools' ffmpeg (build-tools.sh).
    local ff="${TOOLS_DIR:-$HERE/build/$ARCH/tools}/bin/ffmpeg"
    [ -x "$ff" ] || die "no ffmpeg at $ff for the check: run build-tools.sh (or set TOOLS_DIR)"
    "$ff" -v error -f lavfi -i color=white:s=900x160 -frames:v 1 \
        -vf "drawtext=fontfile=/System/Library/Fonts/Helvetica.ttc:text=Krevon reads subtitles:fontsize=64:fontcolor=black:x=30:y=45" \
        "$tmp/line.png"
    for a in $ARCHS; do
        out="$(TESSDATA_PREFIX="$STAGE/share/tessdata" arch -"$a" "$STAGE/bin/tesseract" \
               "$tmp/line.png" - --psm 7 2>"$tmp/err.$a" | tr -d '[:space:]')"
        [ "$out" = Krevonreadssubtitles ] || { echo "  $a: read '$out' ($(cat "$tmp/err.$a"))"; bad=1; }
        [ -s "$tmp/err.$a" ] && { echo "  $a: said on stderr: $(cat "$tmp/err.$a")"; bad=1; }
    done
    rm -rf "$tmp"
    [ "$bad" = 0 ] || die "the staged files failed the checks above"
    say "Check passed: tesseract and $(ls "$STAGE"/lib | wc -l | tr -d ' ') libraries, each $want(minos $MIN_MACOS); reads a picture in each"
}

case "${1:-all}" in
    fetch) fetch ;;
    build) build_all ;;
    stage) stage ;;
    check) check ;;
    all) fetch; build_all; stage; check ;;
    cv2) shift; fetch; build_cv2 "$@" ;;
    *) echo "usage: KREVON_ARCH=arm64|x86_64 $0 [all | fetch | build | stage | check | cv2 <python3>]" >&2; exit 2 ;;
esac
