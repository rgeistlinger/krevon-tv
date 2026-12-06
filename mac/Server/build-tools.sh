#!/bin/bash
# build-tools.sh — the programs inside Krevon Server.app: ffmpeg, ffprobe
# and mpv, built from upstream release tarballs (Server/tools-versions.txt)
# for one architecture (KREVON_ARCH).
#
#   Server/build-tools.sh [all | fetch | build | stage | check]
#
#   fetch  download what tools-versions.txt lists into the sources folder
#          and check each one's SHA-256
#   build  for KREVON_ARCH build every package
#          into that architecture's prefix
#   stage  Server/build/<arch>/tools: bin/{ffmpeg,ffprobe,mpv} and the libraries
#          they need in lib/, each that architecture only, named @rpath/..., the
#          programs finding lib/ through @executable_path/../lib; symbols
#          stripped; signed ad hoc (build-app.sh signs them for real)
#   check  every file that architecture only, minimum macOS 15.0, no
#          dependency outside the folder but macOS's own; and ffmpeg has
#          what the server asks of it
#   all    all four (the default)
#
# Why these and how (2026-11-30, the Mac server app): the Docker image
# runs Debian's ffmpeg and mpv, which are GPL builds with x264; the
# server encodes with libx264 whatever the hardware (screens, bumpers)
# and with VideoToolbox where the Mac has it (krevon/video_encoder.py),
# fingerprints audio with ffmpeg's chromaprint muxer (intro and credits
# matching) and runs mpv for the Live TV broadcast. So FFmpeg here is
# --enable-gpl with every built-in part on and only the outside
# libraries named below. This build is GPL-2.0-or-later as a whole; its
# sources are what tools-versions.txt lists, with this script.
#
# Sources: ../mac-server-sources/<set>; build: ../mac-server-tools/<set>
# (the "set" line of tools-versions.txt). Needs Xcode, meson, ninja,
# pkg-config, nasm, cmake, python3 and curl on the PATH. The x86_64 half
# is cross-compiled on an Apple Silicon Mac; its test programs run under
# Rosetta.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
VERSIONS="$HERE/tools-versions.txt"
MIN_MACOS=15.0
# One app per architecture (2026-12-02: an Apple silicon app and an
# Intel app, no universal files): KREVON_ARCH=arm64|x86_64 builds that one
# and stages it into build/<arch>/tools.
ARCH="${KREVON_ARCH:-}"
case "$ARCH" in
    arm64|x86_64) ;;
    *) echo "set KREVON_ARCH=arm64 or KREVON_ARCH=x86_64" >&2; exit 2 ;;
esac
ARCHS="$ARCH"

SET="$(awk '$1 == "set" { print $2; exit }' "$VERSIONS")"
[ -n "$SET" ] || { echo "ERROR: no 'set' line in $VERSIONS" >&2; exit 2; }
BASE="$(cd "$HERE/../.." && pwd)"
SOURCES="${KREVON_TOOLS_SOURCES:-$BASE/mac-server-sources/$SET}"
ROOT="${KREVON_TOOLS_ROOT:-$BASE/mac-server-tools/$SET}"
STAGE="${KREVON_TOOLS_STAGE:-$HERE/build/$ARCH/tools}"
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
tarball_of() {
    local p="$1" v url ext
    v="$(pkg_field "$p" 2)"; url="$(pkg_field "$p" 4)"
    case "$url" in
        *.tar.xz) ext=tar.xz ;;
        *.tar.gz) ext=tar.gz ;;
        *.tar.bz2) ext=tar.bz2 ;;
        *) die "unknown archive type: $url" ;;
    esac
    printf '%s-%s.%s\n' "$p" "$v" "$ext"
}

# --- fetch ------------------------------------------------------------

fetch() {
    mkdir -p "$SOURCES"
    local p file sha url got
    : > "$SOURCES/SHA256SUMS.new"
    for p in $(packages); do
        file="$(tarball_of "$p")"; sha="$(pkg_field "$p" 3)"; url="$(pkg_field "$p" 4)"
        if [ ! -f "$SOURCES/$file" ]; then
            say "Downloading $file"
            curl -fL --retry 3 -o "$SOURCES/$file.part" "$url"
            mv "$SOURCES/$file.part" "$SOURCES/$file"
        fi
        got="$(shasum -a 256 "$SOURCES/$file" | cut -d' ' -f1)"
        [ "$got" = "$sha" ] || die "$file: SHA-256 is $got, tools-versions.txt says $sha"
        printf '%s  %s\n' "$sha" "$file" >> "$SOURCES/SHA256SUMS.new"
    done
    cp "$HERE/build-tools.sh" "$VERSIONS" "$SOURCES/"
    (cd "$SOURCES" && shasum -a 256 build-tools.sh tools-versions.txt) >> "$SOURCES/SHA256SUMS.new"
    mv "$SOURCES/SHA256SUMS.new" "$SOURCES/SHA256SUMS"
    say "Sources verified in $SOURCES"
}

# --- toolchain --------------------------------------------------------

setup_env() {   # <arch>
    ARCH="$1"
    SRC="$ROOT/$ARCH/src"; BUILD="$ROOT/$ARCH/build"; PREFIX="$(prefix_of "$ARCH")"
    local t
    for t in meson ninja pkg-config nasm cmake python3 curl xcrun; do
        command -v "$t" >/dev/null || die "$t not found on the PATH"
    done
    SDK="$(xcrun --sdk macosx --show-sdk-path)"
    export SDKROOT="$SDK"
    export MACOSX_DEPLOYMENT_TARGET="$MIN_MACOS"
    export CC="$(xcrun -f clang)" CXX="$(xcrun -f clang++)" OBJC="$(xcrun -f clang)"
    local common="-arch $ARCH -mmacosx-version-min=$MIN_MACOS -isysroot $SDK"
    export CFLAGS="$common" CXXFLAGS="$common" OBJCFLAGS="$common"
    export LDFLAGS="$common -Wl,-headerpad_max_install_names"
    export PKG_CONFIG_LIBDIR="$PREFIX/lib/pkgconfig"
    export PKG_CONFIG_PATH=""
    unset CPATH C_INCLUDE_PATH CPLUS_INCLUDE_PATH OBJC_INCLUDE_PATH LIBRARY_PATH \
          DYLD_LIBRARY_PATH CMAKE_PREFIX_PATH || true
    mkdir -p "$PREFIX/lib/pkgconfig" "$BUILD"
    MESON_MACHINE=(--native-file "$BUILD/native.ini")
    printf "[binaries]\ncmake = '/usr/bin/false'\n" > "$BUILD/native.ini"
    HOST_FLAG=()
    if [ "$ARCH" != "$(uname -m)" ]; then
        local cpu="$ARCH"; [ "$ARCH" = arm64 ] && cpu=aarch64
        local q="'-arch', '$ARCH', '-mmacosx-version-min=$MIN_MACOS', '-isysroot', '$SDK'"
        cat > "$BUILD/cross.ini" <<CROSS
[host_machine]
system = 'darwin'
subsystem = 'macos'
kernel = 'xnu'
cpu_family = '$cpu'
cpu = '$cpu'
endian = 'little'

[binaries]
c = '$CC'
cpp = '$CXX'
objc = '$OBJC'
objcpp = '$CXX'
ar = '$(xcrun -f ar)'
strip = '$(xcrun -f strip)'
pkg-config = '$(command -v pkg-config)'
nasm = '$(command -v nasm)'
cmake = '/usr/bin/false'

[properties]
needs_exe_wrapper = false

[built-in options]
c_args = [$q]
cpp_args = [$q]
objc_args = [$q]
objcpp_args = [$q]
c_link_args = [$q, '-Wl,-headerpad_max_install_names']
cpp_link_args = [$q, '-Wl,-headerpad_max_install_names']
objc_link_args = [$q, '-Wl,-headerpad_max_install_names']
objcpp_link_args = [$q, '-Wl,-headerpad_max_install_names']
CROSS
        MESON_MACHINE+=(--cross-file "$BUILD/cross.ini")
        local triple=x86_64; [ "$ARCH" = arm64 ] && triple=aarch64
        HOST_FLAG=(--host="$triple-apple-darwin")
    fi
}

unpack() {   # <package> -> source dir on stdout
    local p="$1" dir="$SRC/$1" q into
    rm -rf "$dir"; mkdir -p "$dir"
    tar -xf "$SOURCES/$(tarball_of "$p")" -C "$dir" --strip-components=1
    for q in $(packages); do
        into="$(pkg_field "$q" 5)"
        [ "${into%%:*}" = "$p" ] || continue
        rm -rf "${dir:?}/${into#*:}"; mkdir -p "$dir/${into#*:}"
        tar -xf "$SOURCES/$(tarball_of "$q")" -C "$dir/${into#*:}" --strip-components=1
    done
    printf '%s\n' "$dir"
}

meson_build() {   # <package> <meson -D options...>
    local p="$1"; shift
    local s b="$BUILD/$p"
    s="$(unpack "$p")"
    rm -rf "$b"
    say "Building $p $(pkg_field "$p" 2) for $ARCH"
    meson setup "$b" "$s" "${MESON_MACHINE[@]}" \
        --prefix="$PREFIX" --libdir=lib --buildtype=release \
        -Ddefault_library=shared --wrap-mode=nofallback "$@" > "$b.setup.log" 2>&1 || {
        tail -30 "$b.setup.log" >&2; die "meson setup failed for $p"; }
    ninja -C "$b" -j "$JOBS" > "$b.build.log" 2>&1 || { tail -30 "$b.build.log" >&2; die "$p failed to build"; }
    ninja -C "$b" install >/dev/null
}

# --- the packages -----------------------------------------------------

build_x264() {
    local s b="$BUILD/x264"
    s="$(unpack x264)"
    rm -rf "$b"; mkdir -p "$b"
    say "Building x264 $(pkg_field x264 2) for $ARCH"
    # The library only (FFmpeg encodes with it); assembly through nasm
    # on x86_64 and clang on arm64.
    (cd "$b" && AS="$([ "$ARCH" = x86_64 ] && command -v nasm || echo "$CC")" \
        "$s/configure" --prefix="$PREFIX" ${HOST_FLAG[@]+"${HOST_FLAG[@]}"} \
        --enable-shared --disable-static --enable-pic --disable-cli \
        --disable-lavf --disable-swscale --disable-ffms --disable-gpac --disable-lsmash \
        --extra-cflags="$CFLAGS" --extra-ldflags="$LDFLAGS" --sysroot="$SDK" \
        > "$b.configure.log" 2>&1) || { tail -30 "$b.configure.log" >&2; die "x264 configure failed"; }
    make -C "$b" -j "$JOBS" > "$b.build.log" 2>&1 || { tail -30 "$b.build.log" >&2; die "x264 failed to build"; }
    make -C "$b" install > /dev/null
    # x264 names its library by version only; give it an @rpath name.
    install_name_tool -id "@rpath/$(basename "$(readlink -f "$PREFIX/lib/libx264.dylib")")" \
        "$(readlink -f "$PREFIX/lib/libx264.dylib")"
}

build_chromaprint() {
    local s b="$BUILD/chromaprint"
    s="$(unpack chromaprint)"
    rm -rf "$b"; mkdir -p "$b"
    say "Building chromaprint $(pkg_field chromaprint 2) for $ARCH"
    cmake -S "$s" -B "$b" -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX="$PREFIX" \
        -DCMAKE_OSX_ARCHITECTURES="$ARCH" -DCMAKE_OSX_DEPLOYMENT_TARGET="$MIN_MACOS" \
        -DCMAKE_OSX_SYSROOT="$SDK" -DCMAKE_INSTALL_NAME_DIR='@rpath' \
        -DCMAKE_PREFIX_PATH="$PREFIX" \
        -DCMAKE_IGNORE_PREFIX_PATH="/opt/local;/opt/homebrew;/usr/local" \
        -DCMAKE_DISABLE_FIND_PACKAGE_FFmpeg=ON -DCMAKE_DISABLE_FIND_PACKAGE_FFMPEG=ON \
        -DBUILD_SHARED_LIBS=ON -DBUILD_TOOLS=OFF -DBUILD_TESTS=OFF -DFFT_LIB=vdsp \
        > "$b.configure.log" 2>&1 || { tail -30 "$b.configure.log" >&2; die "chromaprint configure failed"; }
    cmake --build "$b" -j "$JOBS" > "$b.build.log" 2>&1 || { tail -30 "$b.build.log" >&2; die "chromaprint failed to build"; }
    cmake --install "$b" > /dev/null
}

build_dav1d() {
    meson_build dav1d \
        -Denable_tools=false -Denable_tests=false -Denable_examples=false \
        -Denable_docs=false
}

build_freetype() {
    meson_build freetype \
        -Dbrotli=disabled -Dbzip2=disabled -Dharfbuzz=disabled -Dpng=disabled \
        -Dzlib=disabled -Dtests=disabled
}

build_fribidi() {
    meson_build fribidi -Ddocs=false -Dbin=false -Dtests=false -Ddeprecated=false
}

build_harfbuzz() {
    meson_build harfbuzz \
        -Dfreetype=enabled \
        -Dglib=disabled -Dgobject=disabled -Dcairo=disabled -Dchafa=disabled \
        -Dpng=disabled -Dzlib=disabled -Dicu=disabled -Dgraphite=disabled \
        -Dgraphite2=disabled -Dfontations=disabled -Dcoretext=disabled \
        -Dharfrust=disabled -Dkbts=disabled -Dwasm=disabled -Draster=disabled \
        -Dvector=disabled -Dgpu=disabled -Dgpu_demo=disabled -Dsubset=disabled \
        -Dtests=disabled -Dintrospection=disabled -Ddocs=disabled \
        -Dutilities=disabled -Dbenchmark=disabled
}

build_libass() {
    meson_build libass \
        -Dcoretext=enabled -Drequire-system-font-provider=true \
        -Dfontconfig=disabled -Ddirectwrite=disabled -Dlibunibreak=disabled \
        -Dasm=enabled -Dtest=disabled -Dcompare=disabled -Dprofile=disabled \
        -Dfuzz=disabled -Dcheckasm=disabled
}

build_ffmpeg() {
    local s b="$BUILD/ffmpeg"
    s="$(unpack ffmpeg)"
    rm -rf "$b"; mkdir -p "$b"
    say "Building ffmpeg $(pkg_field ffmpeg 2) for $ARCH"
    local ffarch=x86_64 cross=()
    [ "$ARCH" = arm64 ] && ffarch=aarch64
    [ "$ARCH" != "$(uname -m)" ] && cross=(--enable-cross-compile)
    # GPL with x264, as the Docker image's Debian ffmpeg. Every built-in
    # decoder, encoder, muxer, demuxer and filter; outside libraries only
    # those named. TLS is macOS's Secure Transport; hardware video through
    # VideoToolbox, AAC through AudioToolbox as well as FFmpeg's own.
    # libavdevice stays: its lavfi input is the server's test patterns and
    # silent audio (-f lavfi); with autodetect off it has no capture devices.
    (cd "$b" && env -u CFLAGS -u CXXFLAGS -u OBJCFLAGS -u LDFLAGS "$s/configure" \
        --prefix="$PREFIX" --install-name-dir='@rpath' \
        --enable-shared --disable-static --enable-pic \
        --arch="$ffarch" --target-os=darwin ${cross[@]+"${cross[@]}"} --x86asmexe=nasm \
        --cc="$CC" --cxx="$CXX" --objcc="$OBJC" \
        --extra-cflags="$CFLAGS" --extra-objcflags="$OBJCFLAGS" --extra-ldflags="$LDFLAGS" \
        --extra-libs=-liconv --pkg-config=pkg-config \
        --enable-gpl --enable-libx264 --enable-chromaprint --enable-libdav1d \
        --enable-libass --enable-libfreetype --enable-libharfbuzz --enable-libfribidi \
        --disable-autodetect --disable-doc --disable-ffplay \
        --enable-videotoolbox --enable-audiotoolbox --enable-securetransport \
        --enable-zlib --enable-bzlib --enable-iconv \
        > "$b.configure.log" 2>&1) || { tail -30 "$b.configure.log" >&2; die "ffmpeg configure failed"; }
    make -C "$b" -j "$JOBS" > "$b.build.log" 2>&1 || { tail -30 "$b.build.log" >&2; die "ffmpeg failed to build"; }
    make -C "$b" install >/dev/null
}

build_libplacebo() {
    # mpv needs it; the Live TV broadcast renders nothing to a screen, so
    # no GPU API at all.
    meson_build libplacebo \
        -Dopengl=disabled -Dvulkan=disabled -Dd3d11=disabled -Dglslang=disabled \
        -Dshaderc=disabled -Dlcms=disabled -Ddovi=enabled -Dlibdovi=disabled \
        -Dunwind=disabled -Dxxhash=disabled -Ddemos=false -Dtests=false \
        -Dbench=false -Dfuzz=false
}

build_mpv() {
    # The mpv program, for the Live TV broadcaster: it plays the schedule
    # into its encoder (--o) and takes commands over its IPC socket. No
    # window, no audio device, no scripting.
    meson_build mpv \
        -Dlibmpv=false -Dcplayer=true -Dgpl=true -Dbuild-date=false \
        -Dtests=false -Dfuzzers=false \
        -Dcocoa=disabled -Dgl=disabled -Dgl-cocoa=disabled -Dvideotoolbox-gl=disabled \
        -Dswift-build=disabled -Dmacos-cocoa-cb=disabled \
        -Dmacos-media-player=disabled -Dmacos-touchbar=disabled \
        -Dcoreaudio=disabled -Davfoundation=disabled -Daudiounit=disabled \
        -Dzlib=enabled -Diconv=enabled \
        -Dplain-gl=disabled -Dvideotoolbox-pl=disabled -Dvulkan=disabled \
        -Dshaderc=disabled -Dspirv-cross=disabled -Degl=disabled \
        -Dx11=disabled -Dwayland=disabled -Dsdl2-video=disabled -Dsdl2-audio=disabled \
        -Dsdl2-gamepad=disabled -Dsixel=disabled -Dcaca=disabled \
        -Dlua=disabled -Djavascript=disabled -Dcplugins=disabled \
        -Dlibarchive=disabled -Dlibbluray=disabled -Ddvdnav=disabled -Ddvda=disabled \
        -Dcdda=disabled -Ddvbin=disabled -Dlibavdevice=disabled -Dlibcurl=disabled \
        -Drubberband=disabled -Dvapoursynth=disabled -Dzimg=disabled \
        -Dlcms2=disabled -Djpeg=disabled -Duchardet=disabled -Dsubrandr=disabled \
        -Djack=disabled -Dopenal=disabled -Dpipewire=disabled -Dpulse=disabled \
        -Dsndio=disabled -Doss-audio=disabled \
        -Dhtml-build=disabled -Dmanpage-build=disabled -Dpdf-build=disabled
}

build_all() {
    [ -f "$SOURCES/SHA256SUMS" ] || die "no sources yet: run '$0 fetch' first"
    local a
    for a in $ARCHS; do
        setup_env "$a"
        rm -rf "$PREFIX"; mkdir -p "$PREFIX/lib/pkgconfig"
        build_x264
        build_chromaprint
        build_dav1d
        build_freetype
        build_fribidi
        build_harfbuzz
        build_libass
        build_ffmpeg
        build_libplacebo
        build_mpv
        say "Tools for $ARCH built in $PREFIX"
    done
}

# --- stage ------------------------------------------------------------

PROGRAMS=(ffmpeg ffprobe mpv)

prefix_deps() {   # <file> <prefix>
    local dep
    for dep in $(otool -L "$1" | awk 'NR > 1 { print $1 }'); do
        case "$dep" in
            "$2"/lib/*) printf '%s\n' "$dep" ;;
            @rpath/*) printf '%s\n' "$2/lib/${dep#@rpath/}" ;;
        esac
    done
}

# One architecture's copy, ready to bundle: dependencies in the prefix
# named @rpath/<name>, no rpaths from the build machine (a program gets
# @executable_path/../lib), local and debug symbols stripped.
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
    [ "$kind" = bin ] && install_name_tool -add_rpath "@executable_path/../lib" "$f"
    strip -S -x "$f"
}

stage() {
    local first="${ARCHS%% *}" pfx
    pfx="$(prefix_of "$first")"
    [ -x "$pfx/bin/ffmpeg" ] || die "no ffmpeg in $pfx: run '$0 build' first"
    say "Staging into $STAGE ($ARCHS)"
    rm -rf "$STAGE"; mkdir -p "$STAGE/bin" "$STAGE/lib"
    local work="$ROOT/stage-work"; rm -rf "$work"; mkdir -p "$work"
    # Every library the programs need, under the name they link it by.
    local queue=() seen=" " libs=() lib name dep self p
    for p in "${PROGRAMS[@]}"; do
        for dep in $(prefix_deps "$pfx/bin/$p" "$pfx"); do queue+=("$dep"); done
    done
    while [ ${#queue[@]} -gt 0 ]; do
        lib="${queue[0]}"; queue=("${queue[@]:1}")
        name="$(basename "$lib")"
        case "$seen" in *" $name "*) continue ;; esac
        seen="$seen$name "; libs+=("$name")
        [ -e "$lib" ] || die "$lib is missing"
        self="$(otool -D "$lib" | sed -n 2p)"
        for dep in $(prefix_deps "$lib" "$pfx"); do
            [ "$(basename "$dep")" = "$(basename "$self")" ] && continue
            queue+=("$dep")
        done
    done
    local a slices kind dir
    for entry in "${PROGRAMS[@]/#/bin:}" "${libs[@]/#/lib:}"; do
        kind="${entry%%:*}"; name="${entry#*:}"
        slices=()
        for a in $ARCHS; do
            [ -e "$(prefix_of "$a")/$kind/$name" ] || die "$kind/$name was not built for $a"
            mkdir -p "$work/$a/$kind"
            prepare_slice "$(prefix_of "$a")/$kind/$name" "$(prefix_of "$a")" "$work/$a/$kind/$name" "$kind"
            slices+=("$work/$a/$kind/$name")
        done
        lipo -create "${slices[@]}" -output "$STAGE/$kind/$name"
        codesign --sign - --force "$STAGE/$kind/$name"
    done
    rm -rf "$work"
    say "Staged ${#PROGRAMS[@]} programs and ${#libs[@]} libraries, $(du -sh "$STAGE" | cut -f1)"
}

# --- check ------------------------------------------------------------

check() {
    local f name bad=0 archs want a minos dep
    [ -x "$STAGE/bin/ffmpeg" ] || die "nothing staged in $STAGE"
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
    [ "$bad" = 0 ] || die "the staged tools failed the checks above"
    # What the server asks of ffmpeg (krevon/video_encoder.py,
    # media_segments.py's chromaprint, the HLS and subtitle paths).
    local enc mux
    enc="$("$STAGE/bin/ffmpeg" -hide_banner -encoders 2>/dev/null)"
    mux="$("$STAGE/bin/ffmpeg" -hide_banner -muxers 2>/dev/null)"
    local w
    for w in libx264 h264_videotoolbox aac mjpeg png webvtt mov_text srt; do
        grep -qE "^ [A-Z.]{6} $w " <<<"$enc" || { echo "  ffmpeg has no $w encoder"; bad=1; }
    done
    for w in chromaprint hls mp4 mpegts webvtt image2 null matroska; do
        grep -qE "^ [ DE]+ $w " <<<"$mux" || { echo "  ffmpeg has no $w muxer"; bad=1; }
    done
    for a in $ARCHS; do
        arch -"$a" "$STAGE/bin/ffmpeg" -hide_banner -loglevel error -f lavfi \
            -i testsrc=size=256x256:duration=0.2 -c:v libx264 -f null - \
            || { echo "  ffmpeg ($a) could not encode with libx264"; bad=1; }
        arch -"$a" "$STAGE/bin/mpv" --version >/dev/null || { echo "  mpv ($a) does not run"; bad=1; }
    done
    [ "$bad" = 0 ] || die "the staged tools failed the checks above"
    say "Check passed: $(ls "$STAGE"/bin | wc -l | tr -d ' ') programs, $(ls "$STAGE"/lib | wc -l | tr -d ' ') libraries, each $want(minos $MIN_MACOS); ffmpeg has x264, VideoToolbox and chromaprint"
}

case "${1:-all}" in
    fetch) fetch ;;
    build) build_all ;;
    stage) stage ;;
    check) check ;;
    all) fetch; build_all; stage; check ;;
    *) echo "usage: $0 [all | fetch | build | stage | check]" >&2; exit 2 ;;
esac
