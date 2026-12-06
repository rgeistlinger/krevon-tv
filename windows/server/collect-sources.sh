#!/bin/bash
# collect-sources.sh — the source of what Krevon Server for Windows carries
# beyond Krevon's own code, as one file for the download page: the Windows
# counterpart of the Mac app's Krevon-Server-<version>-mac-source.tar
# (2026-12-02). The FFmpeg it ships is a GPL build (x264), so each release
# has to come with its corresponding source.
#
#   windows/server/collect-sources.sh <version> [<out folder>]
#
# Writes <out>/Krevon-Server-<version>-windows-source.tar (default out: the
# current folder). Downloads are kept in KREVON_WIN_SOURCES/src (default
# ../win-server-sources/src), so a second run fetches only what changed.
#
#   ffmpeg/   The build recipe: BtbN's FFmpeg-Builds at the tag
#             ffmpeg-build.sh pins, and ffmpeg-build.sh itself (Krevon's
#             change to it: no DVD libraries, FFmpeg at a pinned commit);
#             FFmpeg at that commit; and every library the win64
#             gpl-shared build enables with that change, at the commit
#             BtbN's scripts pin: each stage's own download commands, run
#             the way BtbN's download.sh runs them, without Docker.
#   mpv/      mpv at the commit mpv-build.sh pins, and mpv-build.sh itself
#             (how it is built: against that FFmpeg, and statically against
#             libraries of the same build image, whose source is in ffmpeg/).
#   msys2/    MSYS2's source package of each Pango and Tesseract package
#             versions.txt lists.
#   python/   CPython's source, and python-build-standalone at its tag.
#
# Needs git, curl, xz, and svn for the libraries BtbN takes from
# Subversion (LAME, Xvid); without svn those stages are listed as not
# collected.
set -euo pipefail
VERSION="${1:?usage: collect-sources.sh <version> [<out folder>]}"
OUT="$(mkdir -p "${2:-.}" && cd "${2:-.}" && pwd)"
HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
CACHE="${KREVON_WIN_SOURCES:-$REPO/../win-server-sources}/src"
VERSIONS="$HERE/versions.txt"
NAME="Krevon-Server-$VERSION-windows-source"
# BtbN's scripts need bash 4 or later (macOS's /bin/bash is 3.2).
BASH4=""
for b in "${KREVON_BASH:-}" /opt/local/bin/bash /opt/homebrew/bin/bash /usr/local/bin/bash /bin/bash; do
    [ -n "$b" ] && [ -x "$b" ] && [ "$("$b" -c 'echo ${BASH_VERSINFO[0]}')" -ge 4 ] && { BASH4="$b"; break; }
done
[ -n "$BASH4" ] || { echo "needs bash 4 or later (set KREVON_BASH)" >&2; exit 1; }
mkdir -p "$CACHE"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT
TOP="$STAGE/$NAME"
mkdir -p "$TOP/ffmpeg" "$TOP/mpv" "$TOP/msys2" "$TOP/python"
: > "$TOP/NOT-COLLECTED.txt"

url_of() { awk -v n="$1" '$1 == n { print $3 }' "$VERSIONS"; }
fetch() {  # fetch <url> <file in cache>; fails when it can't be had
    if [ ! -s "$CACHE/$2" ]; then
        curl -fsL --retry 3 -o "$CACHE/$2.part" "$1" || { rm -f "$CACHE/$2.part"; return 1; }
        mv "$CACHE/$2.part" "$CACHE/$2"
    fi
    echo "$CACHE/$2"
}

# --- FFmpeg (BtbN's recipe, as ffmpeg-build.sh builds it) ---------------
# The pins (BTBN_TAG, ADDIN, FFMPEG_COMMIT) and krevon_patch_btbn.
source "$HERE/ffmpeg-build.sh"
tag="$BTBN_TAG"; addin="$ADDIN"; commit="$FFMPEG_COMMIT"
echo "==> FFmpeg: BtbN $tag, FFmpeg ${commit:0:10} (addin $addin), without the DVD libraries"
btbn_tar="$(fetch "https://github.com/BtbN/FFmpeg-Builds/archive/refs/tags/$tag.tar.gz" "btbn-$tag.tar.gz")"
cp "$btbn_tar" "$TOP/ffmpeg/FFmpeg-Builds-$tag.tar.gz"
cp "$HERE/ffmpeg-build.sh" "$TOP/ffmpeg/"
cp "$(fetch "https://github.com/FFmpeg/FFmpeg/archive/$commit.tar.gz" "ffmpeg-${commit:0:10}.tar.gz")" \
   "$TOP/ffmpeg/FFmpeg-${commit:0:10}.tar.gz"

btbn="$STAGE/btbn"; mkdir -p "$btbn"
tar -xzf "$btbn_tar" -C "$btbn" --strip-components 1
krevon_patch_btbn "$btbn"
# BtbN's download helpers, as its build image has them.
mkdir -p "$STAGE/bin"
cp "$btbn/images/base/git-mini-clone.sh" "$STAGE/bin/git-mini-clone"
# (BtbN's retry-tool needs GNU timeout and shuf; this one just tries 3 times.)
printf '%s\n' '#!/bin/bash' 'for i in 1 2 3; do "$@" && exit 0; sleep 5; done; exit 1' > "$STAGE/bin/retry-tool"
chmod +x "$STAGE/bin/"*
mkdir -p "$CACHE/btbn-$tag"
for stage in "$btbn"/scripts.d/*.sh "$btbn"/scripts.d/*/*.sh; do
    sname="$(basename "$stage" .sh)"
    tgt="$CACHE/btbn-$tag/$sname.tar.xz"
    # Is it part of the win64 gpl-shared build, and what does it fetch?
    # (Asked every time, cache or not: the answer depends on Krevon's change.)
    cmds="$(cd "$btbn" && PATH="$STAGE/bin:$PATH" "$BASH4" -c '
        set -e
        source util/vars.sh win64 gpl-shared '"${addin}"' >/dev/null
        source "variants/win64-gpl-shared.sh"
        for a in "${ADDINS[@]}"; do source "addins/$a.sh"; done
        source util/dl_functions.sh
        source "'"$stage"'"
        [ -z "${SCRIPT_SKIP:-}" ] || exit 0
        ffbuild_enabled || exit 0
        ffbuild_dockerdl' 2>/dev/null)" || cmds=""
    [ -n "$cmds" ] || continue
    if [ ! -s "$tgt" ]; then
        if echo "$cmds" | grep -q "svn " && ! command -v svn >/dev/null; then
            echo "ffmpeg/$sname: needs svn ($(echo "$cmds" | grep -o "https://svn[^'@]*@[0-9]*" | head -1))" >> "$TOP/NOT-COLLECTED.txt"
            continue
        fi
        echo "    $sname"
        work="$(mktemp -d)"
        if ( cd "$work" && PATH="$STAGE/bin:$PATH" "$BASH4" -c "set -e; $cmds" >/dev/null 2>&1 ); then
            find "$work" -name .git -prune -exec rm -rf {} +
            tar -C "$work" -cJf "$tgt.part" . && mv "$tgt.part" "$tgt"
        else
            echo "ffmpeg/$sname: download failed" >> "$TOP/NOT-COLLECTED.txt"
        fi
        rm -rf "$work"
    fi
    [ -s "$tgt" ] && cp "$tgt" "$TOP/ffmpeg/"
done

# --- mpv (as mpv-build.sh builds it) ---------------------------------------
source "$HERE/mpv-build.sh"
echo "==> mpv $MPV_TAG (${MPV_COMMIT:0:10})"
cp "$(fetch "https://github.com/mpv-player/mpv/archive/$MPV_COMMIT.tar.gz" "mpv-${MPV_COMMIT:0:10}.tar.gz")" \
   "$TOP/mpv/mpv-$MPV_TAG-${MPV_COMMIT:0:10}.tar.gz"
cp "$HERE/mpv-build.sh" "$TOP/mpv/"

# --- MSYS2 (Pango, Tesseract) ---------------------------------------------
echo "==> MSYS2 source packages"
# A source package is named after the package's pkgbase (gettext-runtime
# comes from mingw-w64-gettext), read from the binary package's .PKGINFO.
awk '$1 ~ /^(pango|ocr):/ { print $3 }' "$VERSIONS" | while read -r url; do
    pkg="$(basename "$url")"                        # mingw-w64-ucrt-x86_64-pango-1.58.2-1-any.pkg.tar.zst
    bin="$(fetch "$url" "$pkg")" || { echo "msys2/$pkg: not found" >> "$TOP/NOT-COLLECTED.txt"; continue; }
    info="$(tar -xOf "$bin" .PKGINFO 2>/dev/null || true)"
    pkgbase="$(echo "$info" | sed -n 's/^pkgbase = //p' | head -1)"
    pkgver="$(echo "$info" | sed -n 's/^pkgver = //p' | head -1)"
    [ -n "$pkgbase" ] && [ -n "$pkgver" ] || { echo "msys2/$pkg: no .PKGINFO" >> "$TOP/NOT-COLLECTED.txt"; continue; }
    src="$pkgbase-$pkgver.src.tar.zst"
    [ -s "$TOP/msys2/$src" ] && continue           # several packages, one source
    if out="$(fetch "https://repo.msys2.org/mingw/sources/$src" "$src")"; then
        cp "$out" "$TOP/msys2/"
    else
        echo "msys2/$src: not found" >> "$TOP/NOT-COLLECTED.txt"
    fi
done

# --- Python ---------------------------------------------------------------
py_url="$(url_of python)"
py_tag="$(echo "$py_url" | sed -n 's|.*/releases/download/\([0-9]*\)/.*|\1|p')"
py_ver="$(basename "$py_url" | sed -n 's/^cpython-\([0-9.]*\)%2B.*/\1/p')"
echo "==> CPython $py_ver, python-build-standalone $py_tag"
cp "$(fetch "https://www.python.org/ftp/python/$py_ver/Python-$py_ver.tar.xz" "Python-$py_ver.tar.xz")" "$TOP/python/"
cp "$(fetch "https://github.com/astral-sh/python-build-standalone/archive/refs/tags/$py_tag.tar.gz" "pbs-$py_tag.tar.gz")" \
   "$TOP/python/python-build-standalone-$py_tag.tar.gz"

# --- Not collected, and what is in here ----------------------------------
cp "$VERSIONS" "$TOP/versions.txt"
cp "$0" "$TOP/collect-sources.sh"
( cd "$TOP" && find . -type f ! -name SHA256SUMS -print0 | sort -z | xargs -0 shasum -a 256 > SHA256SUMS )
tar -cf "$OUT/$NAME.tar" -C "$STAGE" "$NAME"
echo "==> $OUT/$NAME.tar  $(du -h "$OUT/$NAME.tar" | cut -f1)"
if [ -s "$TOP/NOT-COLLECTED.txt" ]; then
    echo "Not collected:"; sed 's/^/  /' "$TOP/NOT-COLLECTED.txt"
fi
