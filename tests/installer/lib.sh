# shellcheck shell=bash
# Shared by the install tests (smoke.sh, e2e-build.sh, e2e-release.sh).
# Sourced, not run. (The names set here are used by those scripts.)
# shellcheck disable=SC2034
#
# Names and port of the throw-away server, all overridable so that the
# tests can run beside a real Krevon on the same machine:
#   KREVON_E2E_NAME     project, container and image name (default krevon-e2e).
#                       Empty = the standard names a real install gets.
#   KREVON_E2E_NETWORK  bridge (default) or host
#   KREVON_E2E_BIND     bridge only: the address to publish on (default 127.0.0.1)
#   KREVON_E2E_PORT     default 7995
#   KREVON_FFMPEG_IMAGE a Docker image with ffmpeg, where this machine has none

E2E_NAME="${KREVON_E2E_NAME-krevon-e2e}"
E2E_NETWORK="${KREVON_E2E_NETWORK:-bridge}"
E2E_BIND="${KREVON_E2E_BIND:-127.0.0.1}"
E2E_PORT="${KREVON_E2E_PORT:-7995}"
E2E_CONTAINER="${E2E_NAME:-krevon-master}"
E2E_IMAGE="${E2E_NAME:-krevon-krevon-master}"
E2E_URL="http://127.0.0.1:$E2E_PORT"
TESTS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# The options that give an install the names above.
install_names() {
    if [ -n "$E2E_NAME" ]; then
        printf '%s\n' --project "$E2E_NAME" --container-name "$E2E_NAME" --image-name "$E2E_NAME"
    fi
    printf '%s\n' --network "$E2E_NETWORK" --port "$E2E_PORT"
    [ "$E2E_NETWORK" = bridge ] && printf '%s\n' --bind "$E2E_BIND"
    return 0
}

section() { printf '\n######## %s\n' "$*"; }
pass() { printf '   PASS  %s\n' "$*"; }
fail() { printf '\n   FAIL  %s\n' "$*" >&2; exit 1; }

# expect_ok "what" command…        the command must succeed
expect_ok() {
    local what="$1"; shift
    "$@" || fail "$what (exit $?)"
    pass "$what"
}

# expect_fail "what" command…      the command must fail
expect_fail() {
    local what="$1"; shift
    if "$@"; then fail "$what: it succeeded, and must not"; fi
    pass "$what"
}

# expect_text "what" "needle" file     the file must contain the text
expect_text() {
    grep -qF -- "$2" "$3" || { tail -n 30 "$3" >&2; fail "$1: the output does not say \"$2\""; }
    pass "$1"
}

started_at() { docker inspect -f '{{.State.StartedAt}}' "$E2E_CONTAINER" 2>/dev/null; }
running_build() { docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$E2E_CONTAINER" 2>/dev/null | sed -n 's/^KREVON_BUILD=//p'; }

db_schema() {
    docker exec "$E2E_CONTAINER" python3 -c \
        "import sqlite3; print(sqlite3.connect('file:runtime/krevon_fluid.db?mode=ro', uri=True).execute('PRAGMA user_version').fetchone()[0])"
}

# Not one WARNING or ERROR line in what the server has logged.
expect_clean_log() {
    local lines
    lines="$(docker logs "$E2E_CONTAINER" 2>&1 | grep -E ':(WARNING|ERROR|CRITICAL):' || true)"
    if [ -n "$lines" ]; then
        printf '%s\n' "$lines" | head -n 20 | cut -c 1-300 >&2
        fail "$1: the server's log has WARNING/ERROR lines"
    fi
    pass "$1: no WARNING or ERROR in the server's log"
}

make_media() {
    if ! command -v ffmpeg >/dev/null 2>&1 && [ -z "${KREVON_FFMPEG_IMAGE:-}" ]; then
        fail "no ffmpeg on this machine: install it, or set KREVON_FFMPEG_IMAGE to a Docker image that has it"
    fi
    KREVON_FFMPEG_NAME="${E2E_NAME:-krevon-e2e}-ffmpeg" bash "$TESTS_DIR/make_media.sh" "$1"
}

# A commit in an "upstream" repository that makes the next version (a)
# raise the database's schema number and (b) never report healthy: the
# two things an update has to survive. The server itself starts fine, so
# it takes its pre-upgrade snapshot and stamps the database first —
# exactly the case in which going back must also put the database back.
commit_broken_version() {
    local repo="$1" now next
    now="$(sed -n 's/^SCHEMA_VERSION = \([0-9]*\)$/\1/p' "$repo/krevon/db_schema.py")"
    next=$((now + 1))
    sed -i "s/^SCHEMA_VERSION = $now\$/SCHEMA_VERSION = $next/" "$repo/krevon/db_schema.py"
    sed -i 's/^    return 0 if ok else 1$/    return 1  # install test: this version never reports healthy/' "$repo/docker-healthcheck.py"
    # A file of the installer kit changes too: going back has to put the
    # previous one back.
    printf '\n# install test: this line belongs to the broken version\n' >> "$repo/krevon-server"
    grep -q "^SCHEMA_VERSION = $next\$" "$repo/krevon/db_schema.py" || fail "could not bump SCHEMA_VERSION in the test commit"
    grep -q 'never reports healthy' "$repo/docker-healthcheck.py" || fail "could not break the health check in the test commit"
    git -C "$repo" -c user.name=install-test -c user.email=install-test@example.invalid \
        commit -q -am "install test: schema $next, health check always fails"
    echo "$next"
}

commit_harmless_version() {
    local repo="$1"
    printf '\n- **Install test.** A line the update test adds, to have something new to show.\n' >> "$repo/CHANGELOG.md"
    git -C "$repo" -c user.name=install-test -c user.email=install-test@example.invalid \
        commit -q -am "install test: a harmless newer version"
}
