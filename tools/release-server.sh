#!/usr/bin/env bash
# release-server.sh — cut a Krevon server release.
#
#   tools/release-server.sh 1.2.0
#
# Run on a Linux machine with Docker, in a clean checkout of the commit
# to release. It makes ONE folder, ready to upload, and uploads nothing:
#
#   dist/krevon-server-1.2.0/
#     manifest.json                        what is in the release (read by ./krevon-server)
#     manifest.json.sig                    its signature (with --sign KEY)
#     krevon-server-1.2.0-amd64.tar.gz     the image: `docker save`, gzip
#     krevon-server-1.2.0-kit.tar.gz       the installer kit: the script and the few
#                                          files beside it. What a user downloads first.
#     krevon-server-1.2.0-source.tar       the source of everything in the image
#     krevon-starter-pack-1.0.zip          the optional starter pack (channel
#                                          logos; it has its own version number)
#     SHA256SUMS
#
# Pipeline:
#   1. checks: clean tree, the version is the one in krevon/__init__.py
#   2. build the image from a clean export of the commit (never from the
#      working folder: nothing untracked can get into a release)
#   3. export + gzip + checksum; the installer kit; the starter pack;
#      the manifest
#   4. the SAME first-run test CI runs (tests/installer/smoke.sh): a
#      throw-away install FROM THE RELEASE FOLDER just made, the setup
#      wizard, a station, a schedule, "what is on now" — and not one
#      WARNING or ERROR in the server's log
#   5. the source bundle (tools/source-bundle.sh): long, a few GB
#   6. sign the manifest, write SHA256SUMS, say what to upload
#
# gzip, not zstd: `docker load` reads gzip by itself on every Docker
# there is, so a user needs nothing installed to use the file. zstd
# would be a fifth smaller, but Docker only reads it from version 23,
# and older NAS systems ship older ones.
#
# The version is NOT stamped by this tool: it refuses unless
# krevon/__init__.py already says the version you ask for. Bump it in a
# commit (with the CHANGELOG entry), tag that commit, then run this.
#
# Safe to run again: finished steps are kept (the image export is redone
# only when the image changed). It never touches a running Krevon: the
# test server has its own names and listens on 127.0.0.1 only.
#
# Options:
#   --out DIR               where the release folder goes (default: dist/)
#   --sign KEYFILE          sign the manifest with this private key (openssl)
#   --unsigned-test         build without --sign although the public key is
#                           committed: a test run, never to be published
#   --whats-new FILE        the "what's new" text (default: from CHANGELOG.md)
#   --skip-source-bundle    for a test run; a real release needs the bundle
#   --skip-smoke            do not run the first-run test (never for a real release)
#   --allow-dirty           build the commit although the tree has changes (test runs)
# Environment:
#   KREVON_TRANSCRIPTS=off|cpu|gpu     the image variant (default off)
#   KREVON_RELEASE_IMAGE_NAME          the image's name inside the file (default krevon-server)
#   KREVON_SMOKE_NAME, KREVON_SMOKE_PORT   names and port of the test server
#                                      (default krevon-release-smoke, 7996)
set -euo pipefail

VERSION=""
OUT_BASE=""
SIGN_KEY=""
WHATS_NEW_FILE=""
SKIP_BUNDLE=0
SKIP_SMOKE=0
ALLOW_DIRTY=0
UNSIGNED_TEST=0
while [ $# -gt 0 ]; do
    case "$1" in
        --out) OUT_BASE="$2"; shift ;;
        --sign) SIGN_KEY="$2"; shift ;;
        --whats-new) WHATS_NEW_FILE="$2"; shift ;;
        --skip-source-bundle) SKIP_BUNDLE=1 ;;
        --skip-smoke) SKIP_SMOKE=1 ;;
        --allow-dirty) ALLOW_DIRTY=1 ;;
        --unsigned-test) UNSIGNED_TEST=1 ;;
        -*) echo "unknown option $1" >&2; exit 2 ;;
        *) VERSION="$1" ;;
    esac
    shift
done
[ -n "$VERSION" ] || { echo "usage: release-server.sh <version>   e.g. release-server.sh 1.2.0" >&2; exit 2; }

REPO="$(cd "$(dirname "$0")/.." && pwd)"
VARIANT="${KREVON_TRANSCRIPTS:-off}"
IMAGE_NAME="${KREVON_RELEASE_IMAGE_NAME:-krevon-server}"
SUFFIX=""
[ "$VARIANT" = off ] || SUFFIX="-transcripts-$VARIANT"
OUT_BASE="${OUT_BASE:-$REPO/dist}"
mkdir -p "$OUT_BASE"
OUT="$(cd "$OUT_BASE" && pwd)/krevon-server-$VERSION$SUFFIX"
WORK="$OUT/.work"
STARTED="$(date +%s)"

say() { printf '%s\n' "$*"; }
fail() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
elapsed() { echo "$(( $(date +%s) - $1 )) s"; }

case "$(uname -m)" in
    x86_64|amd64) ARCH=amd64 ;;
    aarch64|arm64) ARCH=arm64 ;;
    *) fail "unsupported machine type $(uname -m)" ;;
esac

# --- 1. checks -------------------------------------------------------------
say "==> [1/6] Checks"
command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1 || fail "Docker does not answer on this machine."
git -C "$REPO" rev-parse --git-dir >/dev/null 2>&1 || fail "$REPO is not a git checkout."
# Tracked files only: the release is built from the commit itself, so
# an untracked file can't get into it — but a changed tracked file would
# be silently left out, and that is what this refuses.
if [ -n "$(git -C "$REPO" status --porcelain --untracked-files=no)" ] && [ "$ALLOW_DIRTY" != 1 ]; then
    git -C "$REPO" status --short --untracked-files=no | head -n 15 >&2
    fail "files of Krevon have uncommitted changes. A release is built from a commit: commit or undo them first."
fi
COMMIT="$(git -C "$REPO" rev-parse HEAD)"
BUILD="$(git -C "$REPO" rev-parse --short HEAD)"
IN_CODE="$(git -C "$REPO" show "HEAD:krevon/__init__.py" | sed -n 's/^__version__[[:space:]]*=[[:space:]]*"\(.*\)".*/\1/p' | head -n 1)"
[ "$IN_CODE" = "$VERSION" ] || fail "krevon/__init__.py at this commit says version \"$IN_CODE\", not \"$VERSION\".
       Bump __version__ (and add the CHANGELOG entry) in a commit, then run this again."
if [ -n "$SIGN_KEY" ]; then
    [ -f "$SIGN_KEY" ] || fail "no key file $SIGN_KEY"
    command -v openssl >/dev/null 2>&1 || fail "--sign needs openssl"
elif git -C "$REPO" show "HEAD:install/release-signing-key.pem" 2>/dev/null | grep -q '^-----BEGIN PUBLIC KEY-----'; then
    # Every copy of ./krevon-server made from this commit checks the
    # manifest's signature, so an unsigned release would be refused.
    [ "$UNSIGNED_TEST" = 1 ] || fail "install/release-signing-key.pem holds Krevon's public key at this commit,
       so a release must be signed: give --sign KEYFILE.
       For a test run that is never published, give --unsigned-test instead."
fi
say "    Krevon $VERSION, build $BUILD, $ARCH, transcripts $VARIANT"
# The player builds this release offers its households' Macs and Windows
# TVs (krevon/client_builds.json, tools/pin-client-builds.py): they are
# the only builds those players will ever get from a server on this
# release, so say which they are.
CLIENTS="$(git -C "$REPO" show "HEAD:krevon/client_builds.json" 2>/dev/null | python3 -c '
import json, sys
try:
    c = json.load(sys.stdin)
except ValueError:
    sys.exit("krevon/client_builds.json is not JSON")
for p, n in (("mac", "build"), ("windows", "number")):
    e = c.get(p)
    print(p + " " + e["version"] + " (" + n + " " + str(e[n]) + ")" if e else p + ": none")
')" || fail "krevon/client_builds.json at this commit cannot be read (tools/pin-client-builds.py writes it)"
say "    Player builds offered with it: $(echo "$CLIENTS" | paste -sd ',' - | sed 's/,/, /g')"
say "    Output: $OUT"
mkdir -p "$WORK"

# --- 2. build from a clean export of the commit ----------------------------
say "==> [2/6] Building the image from commit $BUILD"
T="$(date +%s)"
rm -rf "$WORK/src"
mkdir -p "$WORK/src"
git -C "$REPO" archive --format=tar "$COMMIT" | tar -x -C "$WORK/src"
# The build is part of the name: two builds of one version never share a tag.
IMAGE="$IMAGE_NAME:$VERSION$SUFFIX-$BUILD"
# --pull --no-cache: a release is built from the newest base image and fresh
# package downloads, never from layers an older build left behind. A cached
# layer once gave the x64 image an older ffmpeg than the ARM image built the
# same day, and one source bundle has to cover both.
BUILDX_NO_DEFAULT_ATTESTATIONS=1 docker build --quiet --pull --no-cache \
    --build-arg "KREVON_BUILD=$BUILD" --build-arg "KREVON_TRANSCRIPTS=$VARIANT" \
    -t "$IMAGE" "$WORK/src" > "$WORK/build.log" 2>&1 || { tail -n 30 "$WORK/build.log" >&2; fail "the build failed (log: $WORK/build.log)"; }
IMAGE_ID="$(docker image inspect -f '{{.Id}}' "$IMAGE")"
SCHEMA="$(docker run --rm --name "${KREVON_SMOKE_NAME:-krevon-release-smoke}-probe" --network none "$IMAGE" \
    python3 -c 'from krevon.db_schema import SCHEMA_VERSION; print(SCHEMA_VERSION)')"
say "    built $IMAGE ($IMAGE_ID), database schema $SCHEMA, in $(elapsed "$T")"

# What a distributor has to ship with the image must be IN the image.
docker run --rm --name "${KREVON_SMOKE_NAME:-krevon-release-smoke}-probe" --network none "$IMAGE" sh -c '
    for f in LICENSE NOTICE THIRD_PARTY_NOTICES.md SOURCE.md; do [ -s "/app/$f" ] || { echo "missing in the image: /app/$f"; exit 1; }; done
    have=$(ls /usr/share/doc/*/copyright 2>/dev/null | wc -l); want=$(dpkg-query -W | wc -l)
    [ "$have" -ge $((want * 9 / 10)) ] || { echo "only $have of $want Debian packages have their copyright file"; exit 1; }
    echo "    licence texts in the image: LICENSE, NOTICE, THIRD_PARTY_NOTICES.md, SOURCE.md, $have Debian copyright files"
' || fail "the image does not carry its licence texts"

# --- 3. export, kit, manifest ----------------------------------------------
say "==> [3/6] Exporting"
T="$(date +%s)"
IMAGE_FILE="krevon-server-$VERSION$SUFFIX-$ARCH.tar.gz"
if [ -f "$OUT/$IMAGE_FILE" ] && [ "$(cat "$WORK/exported-image-id" 2>/dev/null)" = "$IMAGE_ID" ]; then
    say "    $IMAGE_FILE is already exported from this image"
else
    rm -f "$OUT/$IMAGE_FILE" "$WORK/exported-image-id"
    docker save "$IMAGE" | tee >(wc -c > "$WORK/saved-bytes") | gzip -6 > "$OUT/$IMAGE_FILE.part"
    mv "$OUT/$IMAGE_FILE.part" "$OUT/$IMAGE_FILE"
    echo "$IMAGE_ID" > "$WORK/exported-image-id"
fi
# What Docker needs on disk to load it, for the installer's disk check
# before it downloads. Depending on how this machine's Docker stores
# images, `docker save` writes the layers unpacked (then that size is
# the answer) or already compressed (then the file is hardly smaller
# than the stream, and the image unpacks to about three and a half
# times it).
SAVED_BYTES="$(tr -d ' \n' < "$WORK/saved-bytes")"
FILE_BYTES="$(wc -c < "$OUT/$IMAGE_FILE" | tr -d ' ')"
LOADED_BYTES=$(( FILE_BYTES * 7 / 2 ))
[ "$SAVED_BYTES" -gt "$LOADED_BYTES" ] && LOADED_BYTES="$SAVED_BYTES"
say "    $IMAGE_FILE: $(du -h "$OUT/$IMAGE_FILE" | awk '{print $1}') (about $(( LOADED_BYTES / 1048576 )) MB once loaded), in $(elapsed "$T")"

# The installer kit: everything ./krevon-server needs on a machine that
# has neither git nor the source. One list, here.
KIT_FILE="krevon-server-$VERSION-kit.tar.gz"
KIT_CONTENT=(
    krevon-server
    install/krevon_server_helper.py
    install/release-source.conf
    install/release-signing-key.pem
    docker-compose.yml
    docker-compose.bridge.yml
    docker-compose.override.yml.example
    .env.example
    README.md LICENSE NOTICE THIRD_PARTY_NOTICES.md SOURCE.md
    SECURITY.md PRIVACY.md CHANGELOG.md
    docs
)
rm -rf "$WORK/kit"
mkdir -p "$WORK/kit/krevon"
( cd "$WORK/src" && tar -cf - "${KIT_CONTENT[@]}" ) | ( cd "$WORK/kit/krevon" && tar -xf - )
chmod +x "$WORK/kit/krevon/krevon-server"
# Same bytes for the same commit: fixed order, fixed times, no owner.
tar --sort=name --mtime="@$(git -C "$REPO" log -1 --format=%ct "$COMMIT")" --owner=0 --group=0 --numeric-owner \
    -C "$WORK/kit" -cf - krevon | gzip -n -9 > "$OUT/$KIT_FILE"
say "    $KIT_FILE: $(du -h "$OUT/$KIT_FILE" | awk '{print $1}')"

# The starter pack: an optional download from the site, never part of
# the image (decision 2026-11-28): a plain zip of channel logos, made
# from starter-pack/ of this commit. The tool is run in the image only
# because that is a Python this script is sure to have.
PACK_FILE=""
if [ -d "$WORK/src/starter-pack" ]; then
    pack_tool() {
        docker run --rm --name "${KREVON_SMOKE_NAME:-krevon-release-smoke}-probe" --network none \
            -v "$WORK/src/starter-pack:/starter-pack:ro" "$IMAGE" \
            python3 /app/tools/build-starter-pack.py --source /starter-pack "$@"
    }
    PACK_FILE="$(pack_tool --name)" || fail "the starter pack does not pass its own check (starter-pack/)"
    case "$PACK_FILE" in krevon-starter-pack-*.zip) ;; *) fail "unexpected starter pack name: $PACK_FILE" ;; esac
    rm -f "$OUT"/krevon-starter-pack-*.zip "$OUT"/krevon-starter-pack-*.zip.part
    pack_tool --stdout > "$OUT/$PACK_FILE.part" || fail "the starter pack could not be made"
    mv "$OUT/$PACK_FILE.part" "$OUT/$PACK_FILE"
    say "    $PACK_FILE: $(du -h "$OUT/$PACK_FILE" | awk '{print $1}')"
fi

# Krevon's own source at this commit (also goes into the source bundle).
SRC_TGZ="$WORK/krevon-$VERSION-$BUILD.tar.gz"
git -C "$REPO" archive --format=tar.gz --prefix="krevon-$VERSION/" -o "$SRC_TGZ" "$COMMIT"

# What's new: the file given, else the bold lead-ins of this version's
# (or the Unreleased) section of CHANGELOG.md.
if [ -n "$WHATS_NEW_FILE" ]; then
    WHATS_NEW="$(head -c 2000 "$WHATS_NEW_FILE")"
else
    WHATS_NEW="$(awk -v v="$VERSION" '
        /^## / { on = (index($0, v) > 0 || $0 ~ /Unreleased/) && !done; if (on) seen = 1; else if (seen) done = 1; next }
        on && /^- \*\*/ { line = $0; sub(/^- \*\*/, "", line); sub(/\*\*.*/, "", line); print "- " line }
    ' "$WORK/src/CHANGELOG.md" | head -n 12)"
fi
json_text() { printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' | awk 'NR > 1 {printf "\\n"} {printf "%s", $0}'; }

write_manifest() {
    local source_file="$1" source_size="$2" source_sha="$3"
    local PACK_SIZE=0 PACK_SHA=""
    if [ -n "$PACK_FILE" ]; then
        PACK_SIZE="$(wc -c < "$OUT/$PACK_FILE" | tr -d ' ')"
        PACK_SHA="$(sha256sum "$OUT/$PACK_FILE" | cut -c 1-64)"
    fi
    # One key per line: ./krevon-server reads this with sed, on machines
    # that have no JSON program.
    cat > "$OUT/manifest.json" <<EOF
{
  "format": 1,
  "name": "Krevon server",
  "version": "$VERSION",
  "build": "$BUILD",
  "commit": "$COMMIT",
  "schema": $SCHEMA,
  "released": "$(date -u -d "@$STARTED" +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || date -u +%Y-%m-%dT%H:%M:%SZ)",
  "transcripts": "$VARIANT",
  "min_script": $(sed -n 's/^SCRIPT_VERSION=\([0-9]*\).*/\1/p' "$WORK/src/krevon-server" | head -n 1),
  "image_ref": "$IMAGE",
  "image_${ARCH}_file": "$IMAGE_FILE",
  "image_${ARCH}_size": $(wc -c < "$OUT/$IMAGE_FILE" | tr -d ' '),
  "image_${ARCH}_sha256": "$(sha256sum "$OUT/$IMAGE_FILE" | cut -c 1-64)",
  "image_${ARCH}_loaded_bytes": $LOADED_BYTES,
  "kit_file": "$KIT_FILE",
  "kit_size": $(wc -c < "$OUT/$KIT_FILE" | tr -d ' '),
  "kit_sha256": "$(sha256sum "$OUT/$KIT_FILE" | cut -c 1-64)",
  "source_file": "$source_file",
  "source_size": ${source_size:-0},
  "source_sha256": "$source_sha",
  "starter_pack_file": "$PACK_FILE",
  "starter_pack_size": $PACK_SIZE,
  "starter_pack_sha256": "$PACK_SHA",
  "whats_new": "$(json_text "$WHATS_NEW")"
}
EOF
}
write_manifest "" 0 ""
rm -f "$OUT/manifest.json.sig"

# --- 4. the first-run test, from this release folder ------------------------
if [ "$SKIP_SMOKE" = 1 ]; then
    say "==> [4/6] First-run test SKIPPED (--skip-smoke): not a release to publish"
else
    say "==> [4/6] First-run test: a throw-away install from this release folder"
    T="$(date +%s)"
    # The test install gives the loaded image its own name and removes
    # it when it uninstalls; a second name keeps the image for step 5.
    docker tag "$IMAGE" "$IMAGE_NAME:keep-$BUILD"
    command -v ffmpeg >/dev/null 2>&1 || export KREVON_FFMPEG_IMAGE="${KREVON_FFMPEG_IMAGE:-$IMAGE_NAME:keep-$BUILD}"
    SMOKE_RC=0
    # An unsigned manifest at this point (signing is the last step).
    KREVON_SMOKE_INSECURE=1 bash "$WORK/src/tests/installer/smoke.sh" "$OUT" "$WORK/smoke" || SMOKE_RC=$?
    docker tag "$IMAGE_NAME:keep-$BUILD" "$IMAGE"
    docker rmi "$IMAGE_NAME:keep-$BUILD" >/dev/null
    [ "$SMOKE_RC" = 0 ] || fail "the first-run test failed. This release must not be published. (Work folder: $WORK/smoke)"
    say "    passed in $(elapsed "$T")"
fi

# --- 5. the source bundle ---------------------------------------------------
SOURCE_FILE=""
if [ "$SKIP_BUNDLE" = 1 ]; then
    say "==> [5/6] Source bundle SKIPPED (--skip-source-bundle): not a release to publish"
else
    say "==> [5/6] Source bundle"
    T="$(date +%s)"
    SOURCE_FILE="krevon-server-$VERSION$SUFFIX-source.tar"
    BUNDLE_RC=0
    KREVON_BUNDLE_CONTAINER="${KREVON_SMOKE_NAME:-krevon-release-smoke}-bundle" \
        bash "$WORK/src/tools/source-bundle.sh" "$IMAGE" "$WORK/source" "$SRC_TGZ" || BUNDLE_RC=$?
    [ "$BUNDLE_RC" = 0 ] || [ "$BUNDLE_RC" = 3 ] || fail "the source bundle could not be made"
    # Not compressed: nearly everything in it already is.
    tar -C "$WORK" --transform "s|^source|krevon-server-$VERSION$SUFFIX-source|" -cf "$OUT/$SOURCE_FILE.part" source
    mv "$OUT/$SOURCE_FILE.part" "$OUT/$SOURCE_FILE"
    cp "$WORK/source/README.txt" "$OUT/SOURCE-BUNDLE-README.txt"
    say "    $SOURCE_FILE: $(du -h "$OUT/$SOURCE_FILE" | awk '{print $1}'), in $(elapsed "$T")"
    write_manifest "$SOURCE_FILE" "$(wc -c < "$OUT/$SOURCE_FILE" | tr -d ' ')" "$(sha256sum "$OUT/$SOURCE_FILE" | cut -c 1-64)"
fi

# --- 6. sign, sum, say what to do -------------------------------------------
say "==> [6/6] Finishing"
if [ -n "$SIGN_KEY" ]; then
    openssl dgst -sha256 -sign "$SIGN_KEY" -out "$OUT/manifest.json.sig" "$OUT/manifest.json"
    PUB="$WORK/src/install/release-signing-key.pem"
    if grep -q '^-----BEGIN PUBLIC KEY-----' "$PUB"; then
        openssl dgst -sha256 -verify "$PUB" -signature "$OUT/manifest.json.sig" "$OUT/manifest.json" >/dev/null \
            || fail "the signature does not verify against install/release-signing-key.pem at this commit:
       the key you signed with is not the one users' copies of the script trust."
        say "    manifest signed; verifies against the public key in this commit"
    else
        say "    manifest signed. NOTE: install/release-signing-key.pem holds no public key yet,"
        say "    so no copy of the script checks this signature (docs/releasing.md, \"Signing\")."
    fi
else
    say "    manifest NOT signed (no --sign KEY)."
fi
( cd "$OUT" && rm -f SHA256SUMS && sha256sum -- * > "$WORK/SHA256SUMS" && mv "$WORK/SHA256SUMS" SHA256SUMS )

say ""
say "Release folder ready ($(elapsed "$STARTED") in all):"
( cd "$OUT" && ls -l | awk 'NR > 1 {printf "    %10.1f MB  %s\n", $5 / 1048576, $9}' )
say ""
if [ "$SKIP_SMOKE" = 1 ] || [ "$SKIP_BUNDLE" = 1 ]; then
    say "This was a TEST run (a step was skipped). Do not publish it."
    exit 0
fi
if [ -z "$SIGN_KEY" ] && [ "$UNSIGNED_TEST" = 1 ]; then
    say "This was a TEST run (--unsigned-test: the manifest is not signed). Do not publish it."
    exit 0
fi
[ "${BUNDLE_RC:-0}" = 0 ] || say "WARNING: the source bundle is INCOMPLETE. Read $OUT/SOURCE-BUNDLE-README.txt before publishing."
cat <<EOF
Nothing was uploaded. When Krevon's download site exists, publish this
release by copying the CONTENTS of
    $OUT
(not the .work folder inside it) to two places on the site:
    <download site>/$VERSION/     kept for good, one folder per version
    <download site>/latest/       replaced by each release: what
                                  ./krevon-server installs by default
and put the kit ($KIT_FILE) where the download page links to it${PACK_FILE:+,
with the starter pack ($PACK_FILE) beside it as an optional download}. Then
tag the release on the PUBLIC repository (the one people clone; Linux TVs
update to that tag), on its commit for this build, and push the tag:
    git tag v$VERSION          (the first release: v1.0.0)
    git push origin v$VERSION
Keep the source bundle available for at least three years after the
last release that shipped this build (SOURCE.md).
The checklist is in docs/releasing.md.
EOF
