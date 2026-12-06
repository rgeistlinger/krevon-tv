#!/bin/bash
# build-pango.sh — the text-layout libraries inside Krevon Server.app that
# its printed Guide needs: Pango and what it stands on, built from upstream
# release tarballs (Server/pango-versions.txt) for one architecture
# (KREVON_ARCH).
#
#   Server/build-pango.sh [all | fetch | build | stage | check]
#
#   fetch  download what pango-versions.txt lists into the sources folder
#          (or take it from the tools' sources) and check each SHA-256
#   build  for KREVON_ARCH build every package
#          into that architecture's prefix
#   stage  Server/build/<arch>/pango/lib: the libraries WeasyPrint opens and the
#          ones they need, each that architecture only, named @rpath/<name> and finding
#          each other through @loader_path; symbols stripped; signed ad hoc
#          (build-app.sh copies them to Contents/Resources/tools/pango and
#          signs them for real)
#   check  every file that architecture only, minimum macOS 15.0, no
#          dependency outside the folder but macOS's own; and each
#          architecture's Python can open them all
#   all    all four (the default)
#
# Why (2026-12-01, the Mac server app): the printed Guide is a PDF made by
# WeasyPrint, which loads libpango, libpangoft2, libgobject, libharfbuzz,
# libharfbuzz-subset and libfontconfig with dlopen() (the Docker image has
# Debian's). The app's Python finds these by their full paths: krevon/
# pango_libs.py maps the names WeasyPrint asks for to this folder, and
# writes a fontconfig file that lists macOS's own fonts. These libraries
# are LGPL-2.1+ (glib, pango, fribidi), MIT (harfbuzz, fontconfig), BSD
# (pcre2) and the FreeType License; their sources are what
# pango-versions.txt lists, with this script.
#
# Sources: ../mac-server-sources/<set>; build: ../mac-server-tools/<set>
# (the "set" line of pango-versions.txt). Needs Xcode, meson, ninja,
# pkg-config, cmake, gperf, python3 and curl on the PATH. The x86_64 half
# is cross-compiled on an Apple Silicon Mac; its build helpers run under
# Rosetta.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
VERSIONS="$HERE/pango-versions.txt"
MIN_MACOS=15.0
# One app per architecture (2026-12-02: an Apple silicon app and an
# Intel app, no universal files): KREVON_ARCH=arm64|x86_64 builds that one
# and stages it into build/<arch>/pango.
ARCH="${KREVON_ARCH:-}"
case "$ARCH" in
    arm64|x86_64) ;;
    *) echo "set KREVON_ARCH=arm64 or KREVON_ARCH=x86_64" >&2; exit 2 ;;
esac
ARCHS="$ARCH"

SET="$(awk '$1 == "set" { print $2; exit }' "$VERSIONS")"
[ -n "$SET" ] || { echo "ERROR: no 'set' line in $VERSIONS" >&2; exit 2; }
BASE="$(cd "$HERE/../.." && pwd)"
SOURCES="${KREVON_PANGO_SOURCES:-$BASE/mac-server-sources/$SET}"
TOOL_SOURCES="$BASE/mac-server-sources/$(awk '$1 == "set" { print $2; exit }' "$HERE/tools-versions.txt")"
ROOT="${KREVON_PANGO_ROOT:-$BASE/mac-server-tools/$SET}"
STAGE="${KREVON_PANGO_STAGE:-$HERE/build/$ARCH/pango}"
prefix_of() { printf '%s\n' "$ROOT/$1/prefix"; }
JOBS="${JOBS:-$(sysctl -n hw.ncpu)}"

# What WeasyPrint opens (weasyprint/text/ffi.py); stage takes these and
# every library of the prefix they need.
ROOT_LIBS=(libgobject-2.0.0.dylib libpango-1.0.0.dylib libpangoft2-1.0.0.dylib
           libharfbuzz.0.dylib libharfbuzz-subset.0.dylib libfontconfig.1.dylib)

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
        if [ ! -f "$SOURCES/$file" ] && [ -f "$TOOL_SOURCES/$file" ]; then
            cp "$TOOL_SOURCES/$file" "$SOURCES/$file"
        fi
        if [ ! -f "$SOURCES/$file" ]; then
            say "Downloading $file"
            curl -fL --retry 3 -o "$SOURCES/$file.part" "$url"
            mv "$SOURCES/$file.part" "$SOURCES/$file"
        fi
        got="$(shasum -a 256 "$SOURCES/$file" | cut -d' ' -f1)"
        [ "$got" = "$sha" ] || die "$file: SHA-256 is $got, pango-versions.txt says $sha"
        printf '%s  %s\n' "$sha" "$file" >> "$SOURCES/SHA256SUMS.new"
    done
    cp "$HERE/build-pango.sh" "$VERSIONS" "$SOURCES/"
    (cd "$SOURCES" && shasum -a 256 build-pango.sh pango-versions.txt) >> "$SOURCES/SHA256SUMS.new"
    mv "$SOURCES/SHA256SUMS.new" "$SOURCES/SHA256SUMS"
    say "Sources verified in $SOURCES"
}

# --- toolchain --------------------------------------------------------

setup_env() {   # <arch>
    ARCH="$1"
    SRC="$ROOT/$ARCH/src"; BUILD="$ROOT/$ARCH/build"; PREFIX="$(prefix_of "$ARCH")"
    local t
    for t in meson ninja pkg-config cmake gperf python3 curl xcrun; do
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
    # macOS's own libffi and expat, which have no pkg-config files.
    cat > "$PREFIX/lib/pkgconfig/libffi.pc" <<PC
Name: libffi
Description: macOS's libffi
Version: 3.4.0
Cflags: -I$SDK/usr/include/ffi
Libs: -lffi
PC
    cat > "$PREFIX/lib/pkgconfig/expat.pc" <<PC
Name: expat
Description: macOS's expat
Version: 2.7.4
Cflags:
Libs: -lexpat
PC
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

meson_build() {   # <package> <wrap mode> <meson -D options...>
    local p="$1" wrap="$2"; shift 2
    local s b="$BUILD/$p"
    s="$(unpack "$p")"
    rm -rf "$b"
    say "Building $p $(pkg_field "$p" 2) for $ARCH"
    meson setup "$b" "$s" "${MESON_MACHINE[@]}" \
        --prefix="$PREFIX" --libdir=lib --buildtype=release \
        -Ddefault_library=shared --wrap-mode="$wrap" "$@" > "$b.setup.log" 2>&1 || {
        tail -30 "$b.setup.log" >&2; die "meson setup failed for $p"; }
    ninja -C "$b" -j "$JOBS" > "$b.build.log" 2>&1 || { tail -30 "$b.build.log" >&2; die "$p failed to build"; }
    ninja -C "$b" install >/dev/null
}

# --- the packages -----------------------------------------------------

build_pcre2() {
    local s b="$BUILD/pcre2"
    s="$(unpack pcre2)"
    rm -rf "$b"; mkdir -p "$b"
    say "Building pcre2 $(pkg_field pcre2 2) for $ARCH"
    # 8-bit only, as glib uses it. No JIT: the app's hardened runtime
    # gives no writable executable memory.
    cmake -S "$s" -B "$b" -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX="$PREFIX" \
        -DCMAKE_OSX_ARCHITECTURES="$ARCH" -DCMAKE_OSX_DEPLOYMENT_TARGET="$MIN_MACOS" \
        -DCMAKE_OSX_SYSROOT="$SDK" -DCMAKE_INSTALL_NAME_DIR='@rpath' \
        -DCMAKE_IGNORE_PREFIX_PATH="/opt/local;/opt/homebrew;/usr/local" \
        -DBUILD_SHARED_LIBS=ON -DBUILD_STATIC_LIBS=OFF -DPCRE2_BUILD_PCRE2_8=ON \
        -DPCRE2_BUILD_PCRE2_16=OFF -DPCRE2_BUILD_PCRE2_32=OFF -DPCRE2_SUPPORT_JIT=OFF \
        -DPCRE2_BUILD_PCRE2GREP=OFF -DPCRE2_BUILD_TESTS=OFF -DPCRE2_SUPPORT_LIBZ=OFF \
        -DPCRE2_SUPPORT_LIBBZ2=OFF -DPCRE2_SUPPORT_LIBREADLINE=OFF -DPCRE2_SUPPORT_LIBEDIT=OFF \
        > "$b.configure.log" 2>&1 || { tail -30 "$b.configure.log" >&2; die "pcre2 configure failed"; }
    cmake --build "$b" -j "$JOBS" > "$b.build.log" 2>&1 || { tail -30 "$b.build.log" >&2; die "pcre2 failed to build"; }
    cmake --install "$b" > /dev/null
}

build_glib() {
    # gettext through glib's own proxy-libintl (unpacked into its
    # subprojects from the pinned tarball; nothing is downloaded).
    meson_build glib nodownload \
        -Dtests=false -Dinstalled_tests=false -Dintrospection=disabled \
        -Dnls=disabled -Dman-pages=disabled -Ddocumentation=false \
        -Ddtrace=disabled -Dsystemtap=disabled -Dsysprof=disabled \
        -Dlibelf=disabled -Dselinux=disabled -Dlibmount=disabled -Dxattr=false \
        -Dglib_debug=disabled
}

build_freetype() {
    meson_build freetype nofallback \
        -Dbrotli=disabled -Dbzip2=disabled -Dharfbuzz=disabled -Dpng=disabled \
        -Dzlib=disabled -Dtests=disabled
}

build_fribidi() {
    meson_build fribidi nofallback -Ddocs=false -Dbin=false -Dtests=false -Ddeprecated=false
}

build_harfbuzz() {
    # With its subsetter (WeasyPrint embeds fonts with it).
    meson_build harfbuzz nofallback \
        -Dfreetype=enabled -Dsubset=enabled \
        -Dglib=disabled -Dgobject=disabled -Dcairo=disabled -Dchafa=disabled \
        -Dpng=disabled -Dzlib=disabled -Dicu=disabled -Dgraphite=disabled \
        -Dgraphite2=disabled -Dfontations=disabled -Dcoretext=disabled \
        -Dharfrust=disabled -Dkbts=disabled -Dwasm=disabled -Draster=disabled \
        -Dvector=disabled -Dgpu=disabled -Dgpu_demo=disabled \
        -Dtests=disabled -Dintrospection=disabled -Ddocs=disabled \
        -Dutilities=disabled -Dbenchmark=disabled
}

build_fontconfig() {
    # Its configuration and cache come from the file krevon/pango_libs.py
    # writes (FONTCONFIG_FILE), never from this build's folders.
    meson_build fontconfig nofallback \
        -Ddoc=disabled -Dnls=disabled -Dtests=disabled -Dtools=disabled \
        -Dcache-build=disabled -Dxml-backend=expat -Diconv=disabled \
        -Dfontations=disabled
}

build_pango() {
    meson_build pango nofallback \
        -Dintrospection=disabled -Dbuild-testsuite=false -Dbuild-examples=false \
        -Dfontconfig=enabled -Dfreetype=enabled -Dcairo=disabled -Dxft=disabled \
        -Dlibthai=disabled -Dsysprof=disabled -Ddocumentation=false -Dman-pages=false
}

build_all() {
    [ -f "$SOURCES/SHA256SUMS" ] || die "no sources yet: run '$0 fetch' first"
    local a
    for a in $ARCHS; do
        rm -rf "$(prefix_of "$a")"
        setup_env "$a"
        build_pcre2
        build_glib
        build_freetype
        build_fribidi
        build_harfbuzz
        build_fontconfig
        build_pango
        say "Pango for $ARCH built in $PREFIX"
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

# One architecture's copy, ready to bundle: named @rpath/<name>, its
# dependencies in the prefix @rpath/<name> too, found beside it
# (@loader_path); no rpaths from the build machine; local and debug
# symbols stripped.
prepare_slice() {   # <source> <prefix> <dest>
    local src="$1" pfx="$2" f="$3" name dep rp
    name="$(basename "$f")"
    cp -L "$src" "$f"; chmod u+w "$f"
    install_name_tool -id "@rpath/$name" "$f"
    for dep in $(otool -L "$f" | awk 'NR > 1 { print $1 }'); do
        case "$dep" in
            "$pfx"/lib/*) install_name_tool -change "$dep" "@rpath/$(basename "$dep")" "$f" ;;
        esac
    done
    for rp in $(otool -l "$f" | awk '/cmd LC_RPATH/ { getline; getline; print $2 }'); do
        install_name_tool -delete_rpath "$rp" "$f"
    done
    install_name_tool -add_rpath "@loader_path" "$f"
    strip -S -x "$f"
}

stage() {
    local first="${ARCHS%% *}" pfx
    pfx="$(prefix_of "$first")"
    [ -e "$pfx/lib/libpango-1.0.0.dylib" ] || die "no Pango in $pfx: run '$0 build' first"
    say "Staging into $STAGE ($ARCHS)"
    rm -rf "$STAGE"; mkdir -p "$STAGE/lib"
    local work="$ROOT/stage-work"; rm -rf "$work"; mkdir -p "$work"
    local queue=() seen=" " libs=() lib name dep self
    for name in "${ROOT_LIBS[@]}"; do queue+=("$pfx/lib/$name"); done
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
    local a slices
    for name in "${libs[@]}"; do
        slices=()
        for a in $ARCHS; do
            [ -e "$(prefix_of "$a")/lib/$name" ] || die "lib/$name was not built for $a"
            mkdir -p "$work/$a"
            prepare_slice "$(prefix_of "$a")/lib/$name" "$(prefix_of "$a")" "$work/$a/$name"
            slices+=("$work/$a/$name")
        done
        lipo -create "${slices[@]}" -output "$STAGE/lib/$name"
        codesign --sign - --force "$STAGE/lib/$name" 2>/dev/null
    done
    rm -rf "$work"
    say "Staged ${#libs[@]} libraries, $(du -sh "$STAGE" | cut -f1)"
}

# --- check ------------------------------------------------------------

check() {
    local f name bad=0 archs want a minos dep
    [ -e "$STAGE/lib/libpango-1.0.0.dylib" ] || die "nothing staged in $STAGE"
    want="$(printf '%s\n' $ARCHS | sort | tr '\n' ' ')"
    for f in "$STAGE"/lib/*; do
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
    [ "$bad" = 0 ] || die "the staged libraries failed the checks above"
    # Each architecture's Python opens what WeasyPrint opens, by full path.
    local py="${PYTHON_RUNTIME:-$HERE/build/$ARCH/python}/bin/python3" lib
    if [ -x "$py" ]; then
        for a in $ARCHS; do
            for lib in "${ROOT_LIBS[@]}"; do
                arch -"$a" "$py" -I -c "import ctypes, sys; ctypes.CDLL(sys.argv[1])" "$STAGE/lib/$lib" \
                    || { echo "  $lib does not open in $a Python"; bad=1; }
            done
        done
    fi
    [ "$bad" = 0 ] || die "the staged libraries failed the checks above"
    say "Check passed: $(ls "$STAGE"/lib | wc -l | tr -d ' ') libraries, each $want(minos $MIN_MACOS)"
}

case "${1:-all}" in
    fetch) fetch ;;
    build) build_all ;;
    stage) stage ;;
    check) check ;;
    all) fetch; build_all; stage; check ;;
    *) echo "usage: $0 [all | fetch | build | stage | check]" >&2; exit 2 ;;
esac
