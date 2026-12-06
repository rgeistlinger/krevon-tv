#!/bin/bash
# build-engine.sh — build Krevon Player's video engine for the Mac from
# upstream release tarballs: libmpv, FFmpeg, and the few libraries they
# need. These are the scripts used to control compilation of the bundled
# LGPL libraries; with the tarballs listed in tools/engine-versions.txt
# they rebuild exactly what Player/KrevonPlayer/Vendor/Engine holds.
#
#   tools/build-engine.sh [all | fetch | build | stage | check]
#
#   fetch  download every tarball listed in engine-versions.txt into the
#          sources folder and check each one's SHA-256 (a tarball already
#          there is checked, not downloaded again); put this script, the
#          version list and the patches next to them and write SHA256SUMS
#   build  for each architecture (arm64, then x86_64): unpack each
#          package afresh, apply its patches from engine-patches/, and
#          build it into that architecture's prefix
#   stage  join each library's two builds into one universal file
#          (lipo) in the app's Vendor/Engine folder (install names
#          @rpath/..., no rpaths, local and debug symbols stripped,
#          ad-hoc signed), with mpv's API headers in
#          Vendor/Engine/include/mpv
#   check  verify what is staged: both architectures in every file,
#          minimum macOS 15.0 in each, and no dependency outside the
#          folder other than macOS's own
#   all    all four, in that order (the default)
#
# Folders, when run from the repository (tools/build-engine.sh):
#   sources  <repo>/../mac-engine-sources/<set>   (KREVON_ENGINE_SOURCES)
#   build    <repo>/../mac-engine/<set>           (KREVON_ENGINE_ROOT)
#            with <arch>/src (unpacked), <arch>/build, <arch>/prefix
#   stage    <repo>/Player/KrevonPlayer/Vendor/Engine
# When run from a copy in the sources folder (as it is handed out with
# the source tarballs), the sources are that folder, the build goes to
# ./mac-engine/<set> under the current directory and the stage to its
# stage/ folder; KREVON_ENGINE_STAGE overrides the stage folder.
# <set> is the "set" line of engine-versions.txt.
#
# What it needs: Xcode (clang, swiftc, the macOS SDK), and on the PATH
# meson, ninja, pkg-config, nasm (x86_64 assembly), python3, curl. Build tools only: nothing
# they come with is linked in. The dependency search sees the prefix
# and the macOS SDK, nothing else (PKG_CONFIG_LIBDIR is the prefix,
# CMake lookups are switched off), and every feature that is not wanted
# is switched off by name. Re-runnable: each build starts from a clean
# unpack.
#
# Target: macOS 15.0 and later, universal (Apple Silicon and Intel).
# The x86_64 half is cross-compiled on an Apple Silicon Mac (meson cross
# file, FFmpeg --enable-cross-compile); configure-time test programs run
# under Rosetta. It also builds on an Intel Mac. KREVON_ENGINE_ARCHS
# narrows the build (e.g. to "arm64" for a quick try; stage then makes
# single-architecture files and check says so).
#
# What is in the engine, and why: see the option lists below. In short,
# the codecs, containers and subtitle formats the Krevon library uses
# (surveyed 2026-11-28) plus the common neighbours of each, http(s)
# with HLS, VideoToolbox hardware decoding, libass subtitles, and the
# filters the player sets. Nothing for X11, DVD, Blu-ray, CD, archives,
# scripting, yt-dlp, encoding or capture.

set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
VERSIONS="$HERE/engine-versions.txt"
PATCHES="$HERE/engine-patches"
MIN_MACOS=15.0
ARCHS="${KREVON_ENGINE_ARCHS:-arm64 x86_64}"

SET="$(awk '$1 == "set" { print $2; exit }' "$VERSIONS")"
[ -n "$SET" ] || { echo "ERROR: no 'set' line in $VERSIONS" >&2; exit 2; }
if [ -d "$HERE/../Player/KrevonPlayer" ]; then
    # In the repository.
    BASE="$(cd "$HERE/../.." && pwd)"
    SOURCES="${KREVON_ENGINE_SOURCES:-$BASE/mac-engine-sources/$SET}"
    ENGINE="${KREVON_ENGINE_ROOT:-$BASE/mac-engine/$SET}"
    VENDOR="${KREVON_ENGINE_STAGE:-$(cd "$HERE/.." && pwd)/Player/KrevonPlayer/Vendor/Engine}"
else
    # A copy next to the source tarballs.
    SOURCES="${KREVON_ENGINE_SOURCES:-$HERE}"
    ENGINE="${KREVON_ENGINE_ROOT:-$PWD/mac-engine/$SET}"
    VENDOR="${KREVON_ENGINE_STAGE:-$ENGINE/stage}"
fi
prefix_of() { printf '%s\n' "$ENGINE/$1/prefix"; }
JOBS="${JOBS:-$(sysctl -n hw.ncpu)}"

say() { printf '==> %s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

# --- the version list -------------------------------------------------

# Fields of one package: version sha256 url into
pkg_field() {
    awk -v p="$1" -v f="$2" '$1 == p && $1 != "set" { print $f; exit }' "$VERSIONS"
}
packages() {
    awk '!/^#/ && NF >= 4 && $1 != "set" { print $1 }' "$VERSIONS"
}
tarball_of() {   # <package> -> file name in the sources folder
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
        [ "$got" = "$sha" ] || die "$file: SHA-256 is $got, engine-versions.txt says $sha"
        printf '%s  %s\n' "$sha" "$file" >> "$SOURCES/SHA256SUMS.new"
    done
    if [ "$SOURCES" != "$HERE" ]; then
        cp "$HERE/build-engine.sh" "$VERSIONS" "$SOURCES/"
        rm -rf "$SOURCES/engine-patches"; cp -R "$PATCHES" "$SOURCES/engine-patches"
    fi
    (cd "$SOURCES" && shasum -a 256 build-engine.sh engine-versions.txt engine-patches/*.patch) \
        >> "$SOURCES/SHA256SUMS.new"
    mv "$SOURCES/SHA256SUMS.new" "$SOURCES/SHA256SUMS"
    say "Sources verified in $SOURCES"
}

# --- toolchain --------------------------------------------------------

setup_env() {   # <arch>
    ARCH="$1"
    SRC="$ENGINE/$ARCH/src"; BUILD="$ENGINE/$ARCH/build"; PREFIX="$(prefix_of "$ARCH")"
    local t
    for t in meson ninja pkg-config nasm python3 curl xcrun; do
        command -v "$t" >/dev/null || die "$t not found on the PATH"
    done
    SDK="$(xcrun --sdk macosx --show-sdk-path)"
    export SDKROOT="$SDK"   # also for compilers run without our flags (FFmpeg's host tools)
    export MACOSX_DEPLOYMENT_TARGET="$MIN_MACOS"
    export CC="$(xcrun -f clang)" CXX="$(xcrun -f clang++)" OBJC="$(xcrun -f clang)"
    local common="-arch $ARCH -mmacosx-version-min=$MIN_MACOS -isysroot $SDK"
    export CFLAGS="$common" CXXFLAGS="$common" OBJCFLAGS="$common"
    export LDFLAGS="$common -Wl,-headerpad_max_install_names"
    # Dependencies come from the prefix and the SDK, never from a package
    # manager's folders.
    export PKG_CONFIG_LIBDIR="$PREFIX/lib/pkgconfig"
    export PKG_CONFIG_PATH=""
    unset CPATH C_INCLUDE_PATH CPLUS_INCLUDE_PATH OBJC_INCLUDE_PATH LIBRARY_PATH \
          DYLD_LIBRARY_PATH CMAKE_PREFIX_PATH || true
    mkdir -p "$PREFIX/lib/pkgconfig" "$BUILD"
    # meson machine files. No CMake in either: meson would otherwise ask
    # CMake for a dependency pkg-config cannot find, and CMake searches
    # /opt/local and /usr/local on its own.
    MESON_MACHINE=(--native-file "$BUILD/native.ini")
    printf "[binaries]\ncmake = '/usr/bin/false'\n" > "$BUILD/native.ini"
    if [ "$ARCH" != "$(uname -m)" ]; then
        # Building for the other architecture: a cross file says so (so
        # dav1d, libass and the rest pick that CPU's code and assembly)
        # and carries the compilers and flags, which meson does not take
        # from the environment for a cross build. Test programs still
        # run (Rosetta on Apple Silicon), so no exe wrapper.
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
    fi
}

unpack() {   # <package> -> source dir on stdout
    local p="$1" dir="$SRC/$1" q into
    rm -rf "$dir"; mkdir -p "$dir"
    tar -xf "$SOURCES/$(tarball_of "$p")" -C "$dir" --strip-components=1
    # Submodules that belong inside this package's tree.
    for q in $(packages); do
        into="$(pkg_field "$q" 5)"
        [ "${into%%:*}" = "$p" ] || continue
        rm -rf "${dir:?}/${into#*:}"; mkdir -p "$dir/${into#*:}"
        tar -xf "$SOURCES/$(tarball_of "$q")" -C "$dir/${into#*:}" --strip-components=1
    done
    # Krevon's patches, if any: engine-patches/<package>-*.patch, in order.
    local patch
    for patch in "$PATCHES/$p"-*.patch; do
        [ -f "$patch" ] || continue
        patch -d "$dir" -p1 --quiet --forward < "$patch" >&2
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
        -Ddefault_library=shared --wrap-mode=nofallback "$@"
    ninja -C "$b" -j "$JOBS"
    ninja -C "$b" install >/dev/null
}

# --- the packages -----------------------------------------------------

build_dav1d() {
    meson_build dav1d \
        -Denable_tools=false -Denable_tests=false -Denable_examples=false \
        -Denable_docs=false
}

build_freetype() {
    # Fonts come from macOS (via CoreText in libass) or are embedded in
    # the video files as plain TrueType/OpenType: no compressed-font,
    # PNG-glyph or HarfBuzz-autohint support needed.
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
    # Fonts through CoreText (macOS's own font list), no Fontconfig.
    meson_build libass \
        -Dcoretext=enabled -Drequire-system-font-provider=true \
        -Dfontconfig=disabled -Ddirectwrite=disabled -Dlibunibreak=disabled \
        -Dasm=enabled -Dtest=disabled -Dcompare=disabled -Dprofile=disabled \
        -Dfuzz=disabled -Dcheckasm=disabled
}

# FFmpeg: everything off, then by name only what the player can meet.
# Library survey (2026-11-28, 19,246 files): containers Matroska/WebM,
# MP4/MOV, MP3, FLAC, MPEG-TS; video H.264, HEVC (8/10-bit), VP9, AV1,
# plus PNG/JPEG cover art; audio AAC, E-AC-3, AC-3, MP3, Opus, FLAC;
# subtitles SubRip, mov_text, VobSub, PGS, ASS, WebVTT, and .srt/.ass
# sidecars. The lists add the usual neighbours of each (MPEG-2/4 and
# AVI for older files, DTS/TrueHD, Vorbis, ALAC, PCM, DVB subtitles,
# closed captions) so a new file in a common format still plays.
FF_DECODERS=(
    # video (av1 = FFmpeg's own decoder, used for VideoToolbox AV1;
    # libdav1d decodes AV1 in software)
    h264 hevc vp8 vp9 av1 libdav1d mpeg1video mpeg2video mpeg4 msmpeg4v3 h263
    # still images: cover art in music files, attached pictures
    mjpeg png
    # audio
    aac aac_latm ac3 eac3 dca truehd mlp mp1float mp2float mp3float flac alac
    opus vorbis pcm_s16le pcm_s16be pcm_s24le pcm_s24be pcm_s32le pcm_f32le
    pcm_u8 pcm_bluray pcm_dvd
    # subtitles: text (mpv renders them through libass) and bitmap
    ass ssa subrip srt webvtt movtext text ccaption dvdsub pgssub dvbsub
)
FF_DEMUXERS=(
    matroska mov avi mpegts mpegps hls
    mp3 aac ac3 eac3 dts truehd flac ogg wav
    srt ass webvtt
)
FF_PARSERS=(
    h264 hevc vp8 vp9 av1 mpegvideo mpeg4video h263 mjpeg png
    aac aac_latm ac3 dca mlp mpegaudio flac opus vorbis
    dvbsub dvdsub
)
# mpv splits Dolby Vision profile 7 streams with this one; the others a
# decoder needs are selected by FFmpeg's configure itself.
FF_BSFS=(dovi_split)
FF_PROTOCOLS=(file http https tls tcp crypto data)
FF_HWACCELS=(
    h264_videotoolbox hevc_videotoolbox vp9_videotoolbox av1_videotoolbox
    mpeg1_videotoolbox mpeg2_videotoolbox mpeg4_videotoolbox h263_videotoolbox
)
FF_FILTERS=(
    # graph plumbing libavfilter inserts by itself
    aformat aresample anull format scale null
    # loudness leveling (the master's /player/audio-config af; loudnorm is
    # what masters before 2026-10-01 send)
    acompressor alimiter loudnorm volume
    # the scrambled-channel effects (VideoPlayer.swift scrambleFilters)
    geq split overlay noise lutyuv
    # mpv inserts vflip for bottom-up images
    vflip
)

join() { local IFS=,; printf '%s' "$*"; }

build_ffmpeg() {
    local s b="$BUILD/ffmpeg"
    s="$(unpack ffmpeg)"
    rm -rf "$b"; mkdir -p "$b"
    say "Building ffmpeg $(pkg_field ffmpeg 2) for $ARCH"
    local ffarch=x86_64 cross=()
    [ "$ARCH" = arm64 ] && ffarch=aarch64
    # x86_64 assembly goes through nasm (--x86asmexe); the other
    # architecture is a cross build whose test programs Rosetta runs.
    [ "$ARCH" != "$(uname -m)" ] && cross=(--enable-cross-compile)
    # Not --enable-gpl, --enable-version3 or --enable-nonfree: the build
    # stays LGPL-2.1-or-later. TLS is macOS's Secure Transport (no TLS
    # library to bundle; certificates are checked against the macOS
    # keychain when mpv's tls-verify is on). -liconv by hand: configure
    # finds iconv.h in the SDK but does not add the library macOS keeps
    # iconv in.
    # (configure also reads CFLAGS etc. from the environment; given once,
    # as options, they are not doubled.)
    (cd "$b" && env -u CFLAGS -u CXXFLAGS -u OBJCFLAGS -u LDFLAGS "$s/configure" \
        --prefix="$PREFIX" --install-name-dir='@rpath' \
        --enable-shared --disable-static --enable-pic \
        --arch="$ffarch" --target-os=darwin ${cross[@]+"${cross[@]}"} --x86asmexe=nasm \
        --cc="$CC" --cxx="$CXX" --objcc="$OBJC" \
        --extra-cflags="$CFLAGS" --extra-objcflags="$OBJCFLAGS" --extra-ldflags="$LDFLAGS" \
        --extra-libs=-liconv --pkg-config=pkg-config \
        --disable-programs --disable-doc --disable-avdevice \
        --disable-autodetect --disable-everything \
        --enable-videotoolbox --enable-securetransport \
        --enable-zlib --enable-bzlib --enable-iconv --enable-libdav1d \
        --enable-decoder="$(join "${FF_DECODERS[@]}")" \
        --enable-demuxer="$(join "${FF_DEMUXERS[@]}")" \
        --enable-parser="$(join "${FF_PARSERS[@]}")" \
        --enable-bsf="$(join "${FF_BSFS[@]}")" \
        --enable-protocol="$(join "${FF_PROTOCOLS[@]}")" \
        --enable-hwaccel="$(join "${FF_HWACCELS[@]}")" \
        --enable-filter="$(join "${FF_FILTERS[@]}")")
    make -C "$b" -j "$JOBS"
    make -C "$b" install >/dev/null
}

build_libplacebo() {
    # OpenGL only (mpv's render API on the Mac), no Vulkan or shader
    # compilers; Dolby Vision metadata handling is its own code (dovi),
    # the external libdovi stays out.
    meson_build libplacebo \
        -Dopengl=enabled -Dvulkan=disabled -Dglslang=disabled -Dshaderc=disabled \
        -Dlcms=disabled -Ddovi=enabled -Dlibdovi=disabled -Dunwind=disabled \
        -Dxxhash=disabled -Ddemos=false -Dtests=false -Dbench=false -Dfuzz=false
}

build_mpv() {
    # libmpv only, LGPL (-Dgpl=false). The player renders through the
    # OpenGL render API (vo=libmpv) with VideoToolbox frames handed to
    # OpenGL (videotoolbox-gl, which needs gl-cocoa) and plays audio
    # through AVFoundation (CoreAudio as the fallback). mpv's Cocoa
    # support needs its small Swift layer (swift-build); the Swift parts
    # for mpv's own window, Now Playing and the Touch Bar stay off.
    meson_build mpv \
        -Dlibmpv=true -Dcplayer=false -Dgpl=false -Dbuild-date=false \
        -Dtests=false -Dfuzzers=false \
        -Dcocoa=enabled -Dgl=enabled -Dgl-cocoa=enabled -Dvideotoolbox-gl=enabled \
        -Dcoreaudio=enabled -Davfoundation=enabled -Daudiounit=disabled \
        -Dzlib=enabled -Diconv=enabled \
        -Dswift-build=enabled -Dswift-flags="-target $ARCH-apple-macos$MIN_MACOS" \
        -Dmacos-cocoa-cb=disabled \
        -Dmacos-media-player=disabled -Dmacos-touchbar=disabled \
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
        build_dav1d
        build_freetype
        build_fribidi
        build_harfbuzz
        build_libass
        build_ffmpeg
        build_libplacebo
        build_mpv
        say "Engine for $ARCH built in $PREFIX"
    done
}

# --- stage into the app's Vendor folder -------------------------------

# Non-system dependencies of a Mach-O file, as paths in its prefix.
# (Anything else is left in place for 'check' to reject.)
prefix_deps() {   # <file> <prefix>
    local dep
    for dep in $(otool -L "$1" | awk 'NR > 1 { print $1 }'); do
        case "$dep" in
            "$2"/lib/*) printf '%s\n' "$dep" ;;
            @rpath/*) printf '%s\n' "$2/lib/${dep#@rpath/}" ;;
        esac
    done
}

# One architecture's copy of a library, made ready to bundle: install
# name @rpath/<name>, dependencies in the prefix named @rpath/..., no
# rpaths (they point into the build machine), local and debug symbols
# stripped.
prepare_slice() {   # <source> <prefix> <dest>
    local src="$1" pfx="$2" f="$3" name dep rp
    name="$(basename "$f")"
    cp -L "$src" "$f"; chmod u+w "$f"
    install_name_tool -id "@rpath/$name" "$f"
    for dep in $(otool -L "$f" | awk 'NR > 2 { print $1 }'); do
        case "$dep" in
            "$pfx"/lib/*) install_name_tool -change "$dep" "@rpath/$(basename "$dep")" "$f" ;;
        esac
    done
    for rp in $(otool -l "$f" | awk '/cmd LC_RPATH/ { getline; getline; print $2 }'); do
        install_name_tool -delete_rpath "$rp" "$f"
    done
    strip -S -x "$f"
}

stage() {
    local first="${ARCHS%% *}" pfx root
    pfx="$(prefix_of "$first")"; root="$pfx/lib/libmpv.2.dylib"
    [ -f "$root" ] || die "no libmpv in $pfx: run '$0 build' first"
    say "Staging into $VENDOR ($ARCHS)"
    rm -rf "$VENDOR"; mkdir -p "$VENDOR/include/mpv"
    local work="$ENGINE/stage-work"; rm -rf "$work"; mkdir -p "$work"
    # Walk libmpv's dependencies; bundle each library under the name it
    # is linked by (libavcodec.63.dylib, not the versioned file).
    local queue=("$root") seen=" " names=() lib name dep self
    while [ ${#queue[@]} -gt 0 ]; do
        lib="${queue[0]}"; queue=("${queue[@]:1}")
        name="$(basename "$lib")"
        case "$seen" in *" $name "*) continue ;; esac
        seen="$seen$name "; names+=("$name")
        [ -e "$lib" ] || die "$lib is missing"
        self="$(otool -D "$lib" | sed -n 2p)"
        for dep in $(prefix_deps "$lib" "$pfx"); do
            [ "$(basename "$dep")" = "$(basename "$self")" ] && continue
            queue+=("$dep")
        done
    done
    # Each architecture's build of it, prepared, then joined into one
    # universal file and signed (ad hoc; the app build signs it again).
    local a slices
    for name in "${names[@]}"; do
        slices=()
        for a in $ARCHS; do
            [ -e "$(prefix_of "$a")/lib/$name" ] || die "$name was not built for $a"
            mkdir -p "$work/$a"
            prepare_slice "$(prefix_of "$a")/lib/$name" "$(prefix_of "$a")" "$work/$a/$name"
            slices+=("$work/$a/$name")
        done
        lipo -create "${slices[@]}" -output "$VENDOR/$name"
        codesign --sign - "$VENDOR/$name"
    done
    rm -rf "$work"
    # The API headers are the same for every architecture.
    cp "$pfx"/include/mpv/{client.h,render.h,render_gl.h,stream_cb.h} "$VENDOR/include/mpv/"
    say "Staged ${#names[@]} libraries, $(du -sh "$VENDOR" | cut -f1)"
}

# --- check ------------------------------------------------------------

check() {
    local f name bad=0 archs want a minos dep rp
    [ -f "$VENDOR/libmpv.2.dylib" ] || die "nothing staged in $VENDOR"
    want="$(printf '%s\n' $ARCHS | sort | tr '\n' ' ')"
    for f in "$VENDOR"/*.dylib; do
        name="$(basename "$f")"
        archs="$(lipo -archs "$f" | tr ' ' '\n' | sort | tr '\n' ' ')"
        [ "$archs" = "$want" ] || { echo "  $name: architectures '$archs', want '$want'"; bad=1; }
        for a in $ARCHS; do
            minos="$(otool -arch "$a" -l "$f" | awk '/cmd LC_BUILD_VERSION/ { b = 1 } b && $1 == "minos" { print $2; exit }')"
            [ "$minos" = "$MIN_MACOS" ] || { echo "  $name ($a): minos '$minos', want $MIN_MACOS"; bad=1; }
            [ "$(otool -arch "$a" -D "$f" | sed -n 2p)" = "@rpath/$name" ] || { echo "  $name ($a): install name is not @rpath/$name"; bad=1; }
            for dep in $(otool -arch "$a" -L "$f" | awk 'NR > 2 { print $1 }'); do
                case "$dep" in
                    @rpath/*) [ -f "$VENDOR/${dep#@rpath/}" ] || { echo "  $name ($a): needs $dep, not in the folder"; bad=1; } ;;
                    /usr/lib/*|/System/Library/*) ;;
                    *) echo "  $name ($a): depends on $dep"; bad=1 ;;
                esac
            done
            rp="$(otool -arch "$a" -l "$f" | awk '/cmd LC_RPATH/ { getline; getline; print $2 }')"
            [ -z "$rp" ] || { echo "  $name ($a): carries an rpath ($rp)"; bad=1; }
        done
    done
    [ "$bad" = 0 ] || die "the staged engine failed the checks above"
    say "Check passed: $(ls "$VENDOR"/*.dylib | wc -l | tr -d ' ') libraries, each $want(minos $MIN_MACOS), only @rpath and macOS dependencies"
}

case "${1:-all}" in
    fetch) fetch ;;
    build) build_all ;;
    stage) stage ;;
    check) check ;;
    all) fetch; build_all; stage; check ;;
    *) echo "usage: $0 [all | fetch | build | stage | check]" >&2; exit 2 ;;
esac
