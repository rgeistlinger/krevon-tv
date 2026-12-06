#!/usr/bin/env bash
# The whole life of a server installed FROM A RELEASE, for real: the
# release tool makes three releases from throw-away commits, a small web
# server on this machine publishes them, and a user's install — a folder
# with nothing in it but the installer kit — goes through install,
# first run, update, an update that fails and is undone, and a refused
# downgrade.
#
#   tests/installer/e2e-release.sh [work folder]
#
# What it proves beyond e2e-build.sh:
#   - tools/release-server.sh produces a release that installs
#     (it runs smoke.sh on each good release itself);
#   - a download that was cut off is continued, and a file that does not
#     match its checksum is refused and deleted;
#   - the install and the update pull nothing and build nothing: the
#     only place contacted is the release folder;
#   - going back after a failed update restores the image, the kit's
#     files and the database.
#
# KREVON_E2E_SOURCE_BUNDLE=1 also makes the source bundle for the first
# release (several GB from Debian and the Python package index; the
# weekly CI run does, pushes do not).
# KREVON_E2E_REUSE_RELEASES=1 keeps the three releases of an earlier run
# in the same work folder (for working on this test itself).
set -euo pipefail
# shellcheck source=tests/installer/lib.sh
. "$(dirname "$0")/lib.sh"

REPO="$(cd "$TESTS_DIR/../.." && pwd)"
WORK="${1:-${KREVON_E2E_DIR:-/tmp/krevon-e2e}}"
mkdir -p "$WORK"
WORK="$(cd "$WORK" && pwd)"
UP="$WORK/release-upstream"
SITE="$WORK/site"
HOME_K="$WORK/user/krevon"
K="$HOME_K/krevon-server"
OUT="$WORK/out.txt"
SITE_PORT="${KREVON_E2E_SITE_PORT:-$((E2E_PORT + 100))}"
SITE_URL="http://127.0.0.1:$SITE_PORT"
GIT=(git -c user.name=install-test -c user.email=install-test@example.invalid -c advice.detachedHead=false)
# The release tool's own test server and image get names from the same family.
export KREVON_SMOKE_NAME="${E2E_NAME:-krevon-e2e}-smoke"
export KREVON_SMOKE_PORT="$((E2E_PORT + 1))"
export KREVON_RELEASE_IMAGE_NAME="${E2E_NAME:-krevon-e2e}-release"

run() {
    local rc=0
    "$K" "$@" > "$OUT" 2>&1 || rc=$?
    sed 's/^/      | /' "$OUT"
    return "$rc"
}

release() {   # release NAME [options…] — cut a release of $UP's HEAD into $SITE/NAME
    local name="$1" version; shift
    version="$(sed -n 's/^__version__[[:space:]]*=[[:space:]]*"\(.*\)".*/\1/p' "$UP/krevon/__init__.py")"
    bash "$UP/tools/release-server.sh" "$version" --out "$WORK/dist-$name" "$@" > "$WORK/release-$name.log" 2>&1 \
        || { tail -n 40 "$WORK/release-$name.log" >&2; fail "the release tool failed for release $name"; }
    grep -E '^==>|^    ' "$WORK/release-$name.log" | sed 's/^/      | /'
    rm -rf "${SITE:?}/$name"
    mkdir -p "$SITE/$name"
    # Moved, not copied: a CI runner has little disk, and each release
    # is most of a gigabyte.
    find "$WORK/dist-$name/krevon-server-$version" -maxdepth 1 -type f -exec mv {} "$SITE/$name/" \;
    rm -rf "$WORK/dist-$name"
    VERSION="$version"
}

mapfile -t NAMES < <(install_names)
if [ "${KREVON_E2E_REUSE_RELEASES:-0}" = 1 ] && [ -f "$SITE/c/manifest.json" ]; then
section "Reusing the releases of an earlier run"
rm -rf "$WORK/user" "$SITE/damaged" "$SITE/signed" "$SITE/tampered" "$SITE/unsigned" "$WORK/signed-kit"
VERSION="$(sed -n 's/^  "version": "\(.*\)",$/\1/p' "$SITE/a/manifest.json")"
NEXT_SCHEMA="$(sed -n 's/^  "schema": \(.*\),$/\1/p' "$SITE/c/manifest.json")"
git -C "$UP" log -1 --format=%s | grep -q 'health check always fails' || git -C "$UP" reset -q --hard "$(sed -n 's/^  "commit": "\(.*\)",$/\1/p' "$SITE/c/manifest.json")"
else
section "Setting up: an upstream to cut releases from"
[ -z "$(git -C "$REPO" status --porcelain)" ] || fail "this repository has uncommitted changes; the test releases what is committed"
rm -rf "$UP" "$SITE" "$WORK/user" "$WORK"/dist-* "$WORK/signed-kit"
"${GIT[@]}" clone -q "$REPO" "$UP"
"${GIT[@]}" -C "$UP" checkout -q -B release-test
# The repository carries the publisher's public key (since 2026-11-28),
# so kits made from it refuse any release not signed with the private
# half, which this test does not have. Take the key out of the test's
# copy; the signing section below puts in one made for the test.
grep -v -e '^-----' -e '^[A-Za-z0-9+/=]*$' "$UP/install/release-signing-key.pem" > "$UP/install/release-signing-key.pem.new" || true
mv "$UP/install/release-signing-key.pem.new" "$UP/install/release-signing-key.pem"
grep -q -- '-----BEGIN' "$UP/install/release-signing-key.pem" && fail "could not take the release key out of the test's copy"
"${GIT[@]}" -C "$UP" commit -q -am "install test: no release key (test releases are signed with one made here)" || true
make_media "$WORK/media"

section "Release A (with its own first-run test)"
T="$(date +%s)"
BUNDLE=(--skip-source-bundle)
[ "${KREVON_E2E_SOURCE_BUNDLE:-0}" = 1 ] && BUNDLE=()
release a ${BUNDLE[@]+"${BUNDLE[@]}"}
echo "      release A took $(( $(date +%s) - T )) s"
BUILD_A="$(sed -n 's/^  "build": "\(.*\)",$/\1/p' "$SITE/a/manifest.json")"
IMAGE_A="$(sed -n 's/^  "image_[a-z0-9]*_file": "\(.*\)",$/\1/p' "$SITE/a/manifest.json")"
[ -n "$BUILD_A" ] && [ -f "$SITE/a/$IMAGE_A" ] || fail "release A is incomplete"
pass "release A: build $BUILD_A, $(du -h "$SITE/a/$IMAGE_A" | awk '{print $1}') image, $(du -h "$SITE/a/"*kit.tar.gz | awk '{print $1}') kit"

section "Release B: a harmless newer version; release C: one that never gets healthy"
commit_harmless_version "$UP"
release b --skip-source-bundle
NEXT_SCHEMA="$(commit_broken_version "$UP")"
# Its own first-run test would (rightly) fail: that is what C is for.
release c --skip-source-bundle --skip-smoke
fi
BUILD_A="$(sed -n 's/^  "build": "\(.*\)",$/\1/p' "$SITE/a/manifest.json")"
IMAGE_A="$(sed -n 's/^  "image_[a-z0-9]*_file": "\(.*\)",$/\1/p' "$SITE/a/manifest.json")"
BUILD_B="$(sed -n 's/^  "build": "\(.*\)",$/\1/p' "$SITE/b/manifest.json")"
BUILD_C="$(sed -n 's/^  "build": "\(.*\)",$/\1/p' "$SITE/c/manifest.json")"
pass "releases: A=$BUILD_A  B=$BUILD_B  C=$BUILD_C (schema $NEXT_SCHEMA, broken on purpose)"

section "A download site on this machine"
python3 "$TESTS_DIR/serve_release.py" "$SITE" "$SITE_PORT" > "$WORK/site.log" 2>&1 &
SERVER=$!
trap 'kill $SERVER 2>/dev/null || true' EXIT
sleep 1
curl -fsS "$SITE_URL/a/manifest.json" >/dev/null || fail "the test download site does not answer"
pass "serving the releases at $SITE_URL"

section "The user's folder: the installer kit and nothing else"
mkdir -p "$WORK/user"
curl -fsS -o "$WORK/user/kit.tar.gz" "$SITE_URL/a/krevon-server-$VERSION-kit.tar.gz"
tar -xzf "$WORK/user/kit.tar.gz" -C "$WORK/user"
[ -x "$K" ] && [ ! -e "$HOME_K/Dockerfile" ] && [ ! -e "$HOME_K/.git" ] || fail "the kit is not a bare installer"
pass "kit unpacked ($(du -sh "$HOME_K" | awk '{print $1}')): no Dockerfile, no git"

section "With no download location set, install says what works"
# The kit names Krevon's download site; empty it here, as on a machine kept
# off the internet, so this test never reaches the real site.
sed -i 's/^RELEASE_URL=.*/RELEASE_URL=/' "$HOME_K/install/release-source.conf"
expect_fail "install with no source" run install --yes --media-dir "$WORK/media" "${NAMES[@]}"
expect_text "…it offers --from" "--from" "$OUT"
expect_text "…and --build, naming what that downloads from" "Docker Hub, Debian and the" "$OUT"
expect_fail "--build in a kit folder is refused" run install --yes --build --media-dir "$WORK/media" "${NAMES[@]}"
expect_text "…because there is no source here" "holds only the installer" "$OUT"

section "A release file that does not match its checksum is refused"
cp -r "$SITE/a" "$SITE/damaged"
python3 - "$SITE/damaged/$IMAGE_A" <<'PY'
import sys
with open(sys.argv[1], "r+b") as f:
    f.seek(4096); f.write(b"\x00" * 64)
PY
expect_fail "install from the damaged release" run install --yes --from "$SITE_URL/damaged" --media-dir "$WORK/media" --data-dir "$WORK/user/data" "${NAMES[@]}"
expect_text "…it says the checksum does not match" "does not match the checksum" "$OUT"
[ -z "$(ls "$HOME_K/.krevon-server/downloads/"*.tar.gz* 2>/dev/null)" ] || fail "the damaged download was left on disk"
[ -z "$(docker ps -aq --filter "name=^/${E2E_CONTAINER}\$")" ] || fail "a container exists after a refused install"
pass "the damaged file was deleted and nothing was installed"
rm -rf "$SITE/damaged"

section "install --from the site, continuing a download that was cut off"
mkdir -p "$HOME_K/.krevon-server/downloads"
head -c 50000000 "$SITE/a/$IMAGE_A" > "$HOME_K/.krevon-server/downloads/$IMAGE_A.part"
: > "$WORK/site.log"
SINCE="$(date +%s)"
T="$(date +%s)"
expect_ok "install from release A" run install --yes --from "$SITE_URL/a" --media-dir "$WORK/media" --data-dir "$WORK/user/data" "${NAMES[@]}"
echo "      install from a release took $(( $(date +%s) - T )) s"
expect_text "it continued the download" "Continuing the download" "$OUT"
grep -q '" 206 ' "$WORK/site.log" || fail "the site saw no continued (206) request"
pass "the site answered a continued request (206)"
[ "$(running_build)" = "$BUILD_A" ] || fail "the server runs $(running_build), not release A ($BUILD_A)"
pass "the server runs release A (build $BUILD_A)"
docker events --since "$SINCE" --until "$(date +%s)" --filter type=image \
    --format '{{.Action}} {{.Actor.Attributes.name}}' > "$WORK/image-events.txt" 2>/dev/null || true
grep -q '^pull' "$WORK/image-events.txt" && { cat "$WORK/image-events.txt" >&2; fail "Docker pulled an image during an install from a release"; }
pass "nothing was pulled, and there is nothing here to build from (image events: $(cut -d' ' -f1 "$WORK/image-events.txt" | sort | uniq -c | tr '\n' ' '))"

section "First run"
expect_ok "wizard, station, schedule, on now" \
    python3 "$TESTS_DIR/first_run.py" --url "$E2E_URL" --media-dir "$WORK/media" --password-file "$WORK/admin-password-release"
expect_clean_log "after the first run"
expect_ok "doctor" run doctor

section "update --check, then update to release B"
BEFORE="$(started_at)"
expect_ok "update --check" run update --check --from "$SITE_URL/b"
expect_text "…it says an update is available" "An update is available" "$OUT"
[ "$(started_at)" = "$BEFORE" ] || fail "--check restarted the server"
T="$(date +%s)"
expect_ok "update to release B" run update --from "$SITE_URL/b"
echo "      update from a release took $(( $(date +%s) - T )) s"
[ "$(running_build)" = "$BUILD_B" ] || fail "the server runs $(running_build), not release B ($BUILD_B)"
pass "the server runs release B (build $BUILD_B)"
expect_clean_log "after the update"
BEFORE="$(started_at)"
expect_ok "update to B again" run update --from "$SITE_URL/b"
expect_text "…is a no-op" "Already up to date" "$OUT"
[ "$(started_at)" = "$BEFORE" ] || fail "a no-op update restarted the server"
pass "the server was not restarted"

section "Going back to an older release is refused"
expect_fail "update to release A" run update --from "$SITE_URL/a"
expect_text "…it explains the database rule" "older code does not open a database" "$OUT"
[ "$(started_at)" = "$BEFORE" ] || fail "a refused downgrade restarted the server"

section "An update that does not come up healthy is undone — database included"
SCHEMA_BEFORE="$(db_schema)"
KIT_SUM_BEFORE="$(sha256sum "$K" | cut -c 1-16)"
T="$(date +%s)"
expect_fail "update to release C" run update --from "$SITE_URL/c" --timeout 60
echo "      failed update and way back took $(( $(date +%s) - T )) s"
expect_text "it says everything was put back" "everything was put back" "$OUT"
[ "$(running_build)" = "$BUILD_B" ] || fail "after going back the server runs $(running_build), not $BUILD_B"
pass "the server runs release B again"
[ "$(db_schema)" = "$SCHEMA_BEFORE" ] || fail "the database is at schema $(db_schema), was $SCHEMA_BEFORE"
pass "the database is at schema $SCHEMA_BEFORE again (release C had made it $NEXT_SCHEMA)"
ls -d "$WORK/user/data/runtime/newer-database-"* >/dev/null 2>&1 || fail "the newer database was not kept aside"
pass "the newer database was kept aside"
[ "$(sha256sum "$K" | cut -c 1-16)" = "$KIT_SUM_BEFORE" ] || fail "the script in the folder is not release B's any more"
pass "the installer files in the folder are release B's again"
expect_ok "the data is all there" \
    python3 "$TESTS_DIR/first_run.py" --url "$E2E_URL" --media-dir "$WORK/media" --password-file "$WORK/admin-password-release"
expect_clean_log "after going back"
expect_ok "doctor after going back" run doctor
expect_ok "status" run status
expect_text "status names the release" "release $VERSION (build $BUILD_B" "$OUT"

section "Signed releases: only the publisher's are accepted"
if command -v openssl >/dev/null 2>&1; then
    # A key pair made here, for this test, in the work folder. It signs
    # nothing but the test releases below and is deleted with them.
    openssl ecparam -name prime256v1 -genkey -noout -out "$WORK/test-key.pem" 2>/dev/null
    git -C "$UP" reset -q --hard HEAD~1                # back to the harmless version
    openssl pkey -in "$WORK/test-key.pem" -pubout >> "$UP/install/release-signing-key.pem" 2>/dev/null
    "${GIT[@]}" -C "$UP" commit -q -am "install test: a release key"
    release signed --skip-source-bundle --skip-smoke --sign "$WORK/test-key.pem"
    [ -s "$SITE/signed/manifest.json.sig" ] || fail "the signed release has no signature file"
    mkdir -p "$WORK/signed-kit"
    tar -xzf "$SITE/signed/krevon-server-$VERSION-kit.tar.gz" -C "$WORK/signed-kit"
    SIGNED_K="$WORK/signed-kit/krevon/krevon-server"
    verify() { local rc=0; "$SIGNED_K" verify "$@" > "$OUT" 2>&1 || rc=$?; sed 's/^/      | /' "$OUT"; return "$rc"; }
    expect_ok "a release signed with the key is accepted" verify --from "$SITE/signed"
    expect_text "…and it says so" "signed with Krevon's release key" "$OUT"
    # Copies that share the big files with the original (hard links);
    # only the manifest and the signature are changed, as new files.
    cp -al "$SITE/signed" "$SITE/tampered"
    sed -i 's/"released": "/"released": "1999-01-01T00:00:00Z was: /' "$SITE/tampered/manifest.json"
    cmp -s "$SITE/signed/manifest.json" "$SITE/tampered/manifest.json" && fail "the test changed the original manifest"
    expect_fail "a manifest changed after signing is refused" verify --from "$SITE/tampered"
    expect_text "…as not signed with the key" "not signed with Krevon's release key" "$OUT"
    # A file changed after signing, the manifest untouched: the optional
    # starter pack too (verify skipped it until 2026-12-03). A new file
    # replaces the hard link, so the original stays as it was.
    cp -al "$SITE/signed" "$SITE/changed-pack"
    PACK="$(ls "$SITE/changed-pack"/krevon-starter-pack-*.zip)"
    cp "$PACK" "$PACK.new" && printf x >> "$PACK.new" && mv "$PACK.new" "$PACK"
    expect_fail "a starter pack changed after signing is refused" verify --from "$SITE/changed-pack"
    cp -al "$SITE/signed" "$SITE/unsigned"
    rm "$SITE/unsigned/manifest.json.sig"
    expect_fail "a release with no signature is refused" verify --from "$SITE/unsigned"
    expect_ok "…unless the person says it is their own build" verify --from "$SITE/unsigned" --insecure-unsigned
    expect_fail "and an install from it stops before anything is asked or written" \
        "$SIGNED_K" install --yes --from "$SITE/unsigned" --media-dir "$WORK/media" "${NAMES[@]}"
    [ ! -e "$WORK/signed-kit/krevon/.env" ] || fail "a refused install wrote a .env"
    pass "nothing was written"
    rm -f "$WORK/test-key.pem"
    BUILD_SIGNED="$(sed -n 's/^  "build": "\(.*\)",$/\1/p' "$SITE/signed/manifest.json")"
else
    echo "   (openssl is not installed here: signing not tested)"
    BUILD_SIGNED=""
fi

section "Offline: the same release from a folder, no web server"
kill "$SERVER" 2>/dev/null || true
trap - EXIT
expect_ok "update --from a folder (already installed: nothing to do)" run update --from "$SITE/b"
expect_text "…is a no-op" "Already up to date" "$OUT"

section "uninstall"
expect_ok "uninstall with its data" run uninstall --delete-data --confirm-delete-data="$WORK/user/data/runtime"
[ -z "$(docker ps -aq --filter "name=^/${E2E_CONTAINER}\$")" ] || fail "the container is still there"
for tag in latest previous failed; do
    docker image inspect "$E2E_IMAGE:$tag" >/dev/null 2>&1 && fail "image $E2E_IMAGE:$tag is still there"
done
[ ! -e "$WORK/user/data/runtime" ] || fail "the data folder is still there"
[ "$(find "$WORK/media" -name '*.mp4' | wc -l | tr -d ' ')" -ge 13 ] || fail "media files are missing"
pass "container, images and data gone; media untouched"
# The names the release tool gave the images it built for A, B and C
# (already gone when an install loaded and renamed that image).
for build in "$BUILD_A" "$BUILD_B" "$BUILD_C" $BUILD_SIGNED; do
    docker rmi "$KREVON_RELEASE_IMAGE_NAME:$VERSION-$build" >/dev/null 2>&1 || true
done

echo
echo "Install-from-release life cycle passed."
