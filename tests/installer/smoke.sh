#!/usr/bin/env bash
# The first-run test of a RELEASE: install it the way a user does, from
# the release folder and nothing else, and take it through its first
# hour.
#
#   tests/installer/smoke.sh <release folder or https address> [work folder]
#
# 1. unpacks the release's installer kit into an empty folder (no source,
#    no Dockerfile: a build is not even possible there);
# 2. ./krevon-server install --from <release> — manifest, checksum,
#    `docker load`;
# 3. checks that Docker pulled nothing while that ran;
# 4. tests/installer/first_run.py: setup wizard, station, schedule,
#    "what is on now";
# 5. not one WARNING or ERROR in the server's log; status, doctor and
#    backup all pass;
# 6. uninstalls, data included.
#
# tools/release-server.sh runs this on every release before it may be
# published; .github/workflows/install.yml runs it weekly and on every
# push. The server it starts has its own names (KREVON_SMOKE_NAME,
# default krevon-release-smoke) and listens on 127.0.0.1 only
# (KREVON_SMOKE_PORT, default 7996): a real Krevon on the same machine
# is not touched.
set -euo pipefail

RELEASE="${1:?usage: smoke.sh <release folder or address> [work folder]}"
WORK="${2:-$(mktemp -d)}"
export KREVON_E2E_NAME="${KREVON_SMOKE_NAME:-krevon-release-smoke}"
export KREVON_E2E_PORT="${KREVON_SMOKE_PORT:-7996}"
export KREVON_E2E_NETWORK=bridge KREVON_E2E_BIND=127.0.0.1
# shellcheck source=tests/installer/lib.sh
. "$(dirname "$0")/lib.sh"

case "$RELEASE" in http://*|https://*) ;; *) RELEASE="$(cd "$RELEASE" && pwd)" ;; esac
rm -rf "$WORK"
mkdir -p "$WORK"
WORK="$(cd "$WORK" && pwd)"
K="$WORK/krevon/krevon-server"
EXTRA=()
[ "${KREVON_SMOKE_INSECURE:-0}" = 1 ] && EXTRA=(--insecure-unsigned)

cleanup() {
    rc=$?
    if [ -f "$WORK/krevon/.env" ]; then
        "$K" uninstall --delete-data --confirm-delete-data="$WORK/data/runtime" >"$WORK/uninstall.log" 2>&1 || true
    fi
    [ "$rc" = 0 ] || echo "   (work folder kept: $WORK)" >&2
    exit "$rc"
}
trap cleanup EXIT

section "The installer kit, in an empty folder"
if [ -d "$RELEASE" ]; then
    KIT="$(ls "$RELEASE"/krevon-server-*-kit.tar.gz | head -n 1)"
else
    KIT="$WORK/kit.tar.gz"
    name="$(curl -fsS "$RELEASE/manifest.json" | sed -n 's/^[[:space:]]*"kit_file"[[:space:]]*:[[:space:]]*"\(.*\)",\{0,1\}$/\1/p')"
    curl -fsS -o "$KIT" "$RELEASE/$name"
fi
tar -xzf "$KIT" -C "$WORK"
[ -x "$K" ] || fail "the kit has no runnable krevon-server"
[ ! -e "$WORK/krevon/Dockerfile" ] || fail "the kit must not contain a Dockerfile"
pass "kit unpacked: $(find "$WORK/krevon" -type f | wc -l | tr -d ' ') files, no Dockerfile"

make_media "$WORK/media"

section "install --from the release"
SINCE="$(date +%s)"
mapfile -t NAMES < <(install_names)
expect_ok "install from the release" \
    "$K" install --yes --from "$RELEASE" --media-dir "$WORK/media" --data-dir "$WORK/data" \
    "${NAMES[@]}" ${EXTRA[@]+"${EXTRA[@]}"}
docker events --since "$SINCE" --until "$(date +%s)" --filter type=image \
    --format '{{.Action}} {{.Actor.Attributes.name}}' > "$WORK/image-events.txt" 2>/dev/null || true
if grep -q '^pull' "$WORK/image-events.txt"; then
    cat "$WORK/image-events.txt" >&2
    fail "Docker pulled an image during an install from a release"
fi
pass "no image was pulled (image events: $(cut -d' ' -f1 "$WORK/image-events.txt" | sort | uniq -c | tr '\n' ' '))"

section "First run"
expect_ok "first run: wizard, station, schedule, on now" \
    python3 "$TESTS_DIR/first_run.py" --url "$E2E_URL" --media-dir "$WORK/media" --password-file "$WORK/admin-password"
expect_clean_log "after the first run"

section "status, doctor, backup"
expect_ok "status says running and healthy" "$K" status
expect_ok "doctor finds nothing" "$K" doctor
expect_ok "backup" "$K" backup "release test"
ls "$WORK/data/runtime/backups/"*releasetest.db >/dev/null 2>&1 || fail "the backup file is not there"
pass "the snapshot file exists"

section "uninstall"
expect_ok "uninstall with its data" "$K" uninstall --delete-data --confirm-delete-data="$WORK/data/runtime"
[ -z "$(docker ps -aq --filter "name=^/${E2E_CONTAINER}\$")" ] || fail "the container is still there"
docker image inspect "$E2E_IMAGE:latest" >/dev/null 2>&1 && fail "the image is still there"
[ -d "$WORK/media/shows" ] || fail "the media folder was touched"
pass "container and image gone, media untouched"
trap - EXIT
rm -rf "$WORK"
echo
echo "Release first-run test passed."
