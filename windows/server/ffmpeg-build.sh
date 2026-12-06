#!/bin/bash
# ffmpeg-build.sh — the FFmpeg that Krevon Server for Windows carries
# (2026-12-03): BtbN's FFmpeg-Builds recipe, win64 gpl-shared 9.1, at a
# pinned tag, built without the DVD libraries (libdvdcss, libdvdread,
# libdvdnav). Krevon never reads DVDs, and libdvdcss is not something to
# hand out with an installer. Everything else is BtbN's build as it is.
#
#   windows/server/ffmpeg-build.sh <out folder>
#
# Runs on a Linux machine with Docker and buildx (it builds every library
# from source in BtbN's build images, then FFmpeg at FFMPEG_COMMIT); writes
# <out>/ffmpeg-<version>-win64-gpl-shared-9.1-krevon.zip, which stage.sh
# takes through versions.txt. collect-sources.sh reads the pins below and
# applies the same change, so the source it collects is this build's.
set -euo pipefail

BTBN_TAG="autobuild-2026-11-30-12-45"
ADDIN="9.1"
FFMPEG_COMMIT="b19b76de5528db185d0887a931957afbb16d3194"   # n9.1-7, release/9.1

# The change Krevon makes to BtbN's recipe, in <recipe folder>. Also used by
# collect-sources.sh, so it must stay a plain function with no side effects
# outside that folder.
krevon_patch_btbn() {
    local dir="$1" f
    # Turn the DVD stages off the way BtbN turns a stage off for a variant:
    # ffbuild_enabled fails, so the stage is not built and FFmpeg is
    # configured without it.
    # (perl, not sed: the same edit on Linux and macOS.)
    for f in "$dir"/scripts.d/50-dvd/*.sh; do
        perl -pi -e 's/^ffbuild_enabled\(\) \{$/ffbuild_enabled() {\n    return -1  # Krevon: no DVD libraries/' "$f"
        grep -q "Krevon: no DVD libraries" "$f" || { echo "could not patch $f" >&2; return 1; }
    done
    # Build FFmpeg at the pinned commit rather than the branch's newest.
    perl -pi -e 's/^    cd ffmpeg$/    cd ffmpeg\n    git checkout --detach '"$FFMPEG_COMMIT"'/' "$dir/build.sh"
    grep -q "git checkout --detach $FFMPEG_COMMIT" "$dir/build.sh" || { echo "could not patch build.sh" >&2; return 1; }
}

# Sourced (by collect-sources.sh): only the pins and the function.
[[ "${BASH_SOURCE[0]}" != "$0" ]] && return 0

OUT="$(mkdir -p "${1:?usage: ffmpeg-build.sh <out folder>}" && cd "$1" && pwd)"
WORK="${KREVON_FFMPEG_WORK:-$HOME/krevon-ffmpeg-build}"
mkdir -p "$WORK"
cd "$WORK"
if [ ! -s "btbn-$BTBN_TAG.tar.gz" ]; then
    curl -fsSL --retry 3 -o "btbn-$BTBN_TAG.tar.gz.part" \
        "https://github.com/BtbN/FFmpeg-Builds/archive/refs/tags/$BTBN_TAG.tar.gz"
    mv "btbn-$BTBN_TAG.tar.gz.part" "btbn-$BTBN_TAG.tar.gz"
fi
rm -rf recipe; mkdir recipe
tar -xzf "btbn-$BTBN_TAG.tar.gz" -C recipe --strip-components 1
krevon_patch_btbn recipe
cd recipe
# Local image names, so nothing is pulled from or pushed to BtbN's registry.
export GITHUB_REPOSITORY="krevon/ffmpeg-builds" REGISTRY_OVERRIDE="local"
# Keep the buildkit cache (.cache) between runs: a second build is quick.
[ -d "$WORK/cache" ] && mv "$WORK/cache" .cache
trap 'mv .cache "$WORK/cache" 2>/dev/null || true' EXIT
NOCLEAN=1 ./makeimage.sh win64 gpl-shared "$ADDIN"
./build.sh win64 gpl-shared "$ADDIN"
zip="$(ls artifacts/*.zip)"
name="$(basename "$zip" .zip)-krevon.zip"
cp "$zip" "$OUT/$name"
( cd "$OUT" && sha256sum "$name" )
