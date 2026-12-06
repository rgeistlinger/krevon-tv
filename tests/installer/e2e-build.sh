#!/usr/bin/env bash
# The whole life of a server that is BUILT FROM SOURCE, for real:
# install, first run, update, an update that fails and is undone, the
# check-up finding problems put there on purpose, uninstall.
#
#   tests/installer/e2e-build.sh [work folder]
#
# It needs Docker, git, python3 and ffmpeg (or KREVON_FFMPEG_IMAGE), and
# it builds the image: the first run downloads from Docker Hub, Debian
# and the Python package index — which is the point of running it weekly
# (.github/workflows/install.yml): it notices when one of those has
# moved under a build that has not changed.
#
# The repository this file is in plays "upstream". Its HEAD is cloned
# twice into the work folder: once as the place updates come from, once
# as the user's install folder (with a space in its path, on purpose).
# Names and port: see lib.sh. Nothing outside the work folder and the
# containers/images of that name is touched.
set -euo pipefail
# shellcheck source=tests/installer/lib.sh
. "$(dirname "$0")/lib.sh"

REPO="$(cd "$TESTS_DIR/../.." && pwd)"
WORK="${1:-${KREVON_E2E_DIR:-/tmp/krevon-e2e}}"
mkdir -p "$WORK"
WORK="$(cd "$WORK" && pwd)"
UP="$WORK/upstream"
HOME_K="$WORK/krevon install"
K="$HOME_K/krevon-server"
OUT="$WORK/out.txt"
GIT=(git -c user.name=install-test -c user.email=install-test@example.invalid -c advice.detachedHead=false)

run() {   # run the script, keep what it printed in $OUT, show it
    local rc=0
    "$K" "$@" > "$OUT" 2>&1 || rc=$?
    sed 's/^/      | /' "$OUT"
    return "$rc"
}

section "Setting up: an upstream and an install folder made from this commit"
[ -z "$(git -C "$REPO" status --porcelain)" ] || fail "this repository has uncommitted changes; the test installs what is committed"
rm -rf "$UP" "$HOME_K"
"${GIT[@]}" clone -q "$REPO" "$UP"
"${GIT[@]}" -C "$UP" checkout -q -B install-test
"${GIT[@]}" clone -q -b install-test "$UP" "$HOME_K"
FIRST="$(git -C "$HOME_K" rev-parse --short HEAD)"
make_media "$WORK/media"
mapfile -t NAMES < <(install_names)

section "A media folder that does not exist is refused"
expect_fail "install with a wrong media path" run install --yes --build --media-dir "$WORK/no-such-folder" "${NAMES[@]}"
expect_text "…and says so" "does not exist" "$OUT"
[ ! -e "$HOME_K/.env" ] || fail "a refused install left a .env behind"
pass "nothing was written"

section "install --build (no questions)"
T="$(date +%s)"
expect_ok "install" run install --yes --build --media-dir "$WORK/media" "${NAMES[@]}"
echo "      install took $(( $(date +%s) - T )) s"
expect_text "it names an address to open" "http://" "$OUT"
[ "$(running_build)" = "$FIRST" ] || fail "the server runs build $(running_build), not $FIRST"
pass "the server runs build $FIRST"

section "First run, as the documentation describes it"
expect_ok "wizard, station, schedule, on now" \
    python3 "$TESTS_DIR/first_run.py" --url "$E2E_URL" --media-dir "$WORK/media" --password-file "$WORK/admin-password"
expect_clean_log "after the first run"

section "status, doctor, backup"
expect_ok "status" run status
expect_ok "doctor: everything fine" run doctor
expect_text "…in those words" "Everything looks fine" "$OUT"
expect_ok "backup" run backup "e2e"
ls "$HOME_K/runtime/backups/"*_e2e.db >/dev/null 2>&1 || fail "no snapshot file"
pass "the snapshot file exists"

section "install again: nothing changes, nothing restarts"
BEFORE="$(started_at)"
expect_ok "install, second time" run install --yes --build
[ "$(started_at)" = "$BEFORE" ] || fail "a second install restarted the server"
pass "the server was not restarted"

section "update with nothing new: a no-op"
expect_ok "update" run update --build
expect_text "…says so" "Already up to date" "$OUT"
[ "$(started_at)" = "$BEFORE" ] || fail "an update with nothing new restarted the server"
pass "the server was not restarted"

section "update to a real newer commit"
commit_harmless_version "$UP"
SECOND="$(git -C "$UP" rev-parse --short HEAD)"
T="$(date +%s)"
expect_ok "update" run update --build
echo "      update took $(( $(date +%s) - T )) s"
[ "$(running_build)" = "$SECOND" ] || fail "after the update the server runs $(running_build), not $SECOND"
pass "the server runs the new build $SECOND"
expect_text "it shows what is new" "Install test." "$OUT"
expect_clean_log "after the update"
SCHEMA_BEFORE="$(db_schema)"

section "an update that does not come up healthy is undone — database included"
NEXT_SCHEMA="$(commit_broken_version "$UP")"
T="$(date +%s)"
expect_fail "update to the broken version" run update --build --timeout 60
echo "      failed update and way back took $(( $(date +%s) - T )) s"
expect_text "it says everything was put back" "everything was put back" "$OUT"
[ "$(running_build)" = "$SECOND" ] || fail "after going back the server runs $(running_build), not $SECOND"
pass "the server runs the previous build $SECOND again"
[ "$(git -C "$HOME_K" rev-parse --short HEAD)" = "$SECOND" ] || fail "the folder's code was not put back"
pass "the code in the folder is the previous commit"
[ "$(db_schema)" = "$SCHEMA_BEFORE" ] || fail "the database is at schema $(db_schema), was $SCHEMA_BEFORE"
pass "the database is at schema $SCHEMA_BEFORE again (the broken version had made it $NEXT_SCHEMA)"
ASIDE="$(ls -d "$HOME_K/runtime/newer-database-"* 2>/dev/null | head -n 1)"
[ -n "$ASIDE" ] && [ -f "$ASIDE/krevon_fluid.db" ] || fail "the newer database was not kept aside"
pass "the newer database was kept, not deleted: ${ASIDE##*/}"
LOGDIR="$(ls -d "$HOME_K/.krevon-server/logs/update-"* | tail -n 1)"
[ -s "$LOGDIR/new-version-container.log" ] || fail "the failed version's log was not saved"
pass "the failed version's log was saved"
expect_ok "the data is all there: sign in, station, schedule, on now" \
    python3 "$TESTS_DIR/first_run.py" --url "$E2E_URL" --media-dir "$WORK/media" --password-file "$WORK/admin-password"
expect_clean_log "after going back"
expect_ok "doctor after going back" run doctor

section "doctor finds problems put there on purpose"
chmod 000 "$WORK/media"
expect_fail "1. media folder made unreadable" run doctor
expect_text "…doctor names the media folder" "media folder" "$OUT"
chmod 755 "$WORK/media"

expect_ok "stop" run stop
expect_fail "2. server stopped" run doctor
expect_text "…doctor says it is stopped" "The server is stopped" "$OUT"

python3 -c "
import socket, sys, time
s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(('127.0.0.1', int(sys.argv[1]))); s.listen(5); time.sleep(600)" "$E2E_PORT" &
BLOCKER=$!
trap 'kill $BLOCKER 2>/dev/null || true' EXIT
sleep 1
expect_fail "3. another program on the port" run doctor
expect_text "…doctor says the port is taken" "is taken by another program" "$OUT"
expect_fail "install refuses while the port is taken" run install --yes --build
expect_text "…and says the port is in use" "already in use" "$OUT"
kill "$BLOCKER" 2>/dev/null || true
trap - EXIT
sleep 1
expect_ok "start" run start
expect_ok "doctor is content again" run doctor

section "uninstall: the container and image go, the data stays"
expect_ok "uninstall" run uninstall --yes
[ -z "$(docker ps -aq --filter "name=^/${E2E_CONTAINER}\$")" ] || fail "the container is still there"
docker image inspect "$E2E_IMAGE:latest" >/dev/null 2>&1 && fail "the image is still there"
[ -f "$HOME_K/runtime/krevon_fluid.db" ] || fail "the database was deleted by a plain uninstall"
[ -f "$HOME_K/.env" ] || fail ".env was deleted by a plain uninstall"
pass "container and image gone; database and .env still there"

section "uninstall --delete-data needs the folder typed, and never touches media"
expect_fail "--delete-data with --yes alone is refused" run uninstall --yes --delete-data
expect_fail "…and with the wrong folder" run uninstall --delete-data --confirm-delete-data=/tmp/wrong
[ -f "$HOME_K/runtime/krevon_fluid.db" ] || fail "data was deleted without confirmation"
expect_ok "with the right folder" run uninstall --delete-data --confirm-delete-data="$HOME_K/runtime"
[ ! -e "$HOME_K/runtime/krevon_fluid.db" ] || fail "the database is still there"
[ ! -e "$HOME_K/.env" ] || fail ".env is still there"
[ -f "$HOME_K/runtime/standby.png" ] || fail "a file that ships with Krevon was deleted from runtime/"
[ "$(find "$WORK/media" -name '*.mp4' | wc -l | tr -d ' ')" -ge 13 ] || fail "media files are missing"
[ -z "$(git -C "$HOME_K" status --porcelain)" ] || fail "the install folder's git tree is not clean after uninstall"
pass "data gone, shipped files and media untouched, git tree clean"

echo
echo "Build-from-source life cycle passed."
