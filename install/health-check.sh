#!/usr/bin/env bash
#
# Krevon player health check.
#
# Run on a player box to get a green/red/yellow report on its
# state. Useful for verifying a fresh install, sanity-checking
# after a sync, or debugging "is the box behaving?" questions.
#
# Usage:
#   bash install/health-check.sh
#   bash install/health-check.sh --port 4243   # another port than the TV's own
#
# The port is the TV's own: server_port in confs/main_config.json, or
# 7978 (the players' default since 2026-11-30) before it's set up.
#
# Exit code:
#   0 — all green
#   1 — at least one red (something broken)
#   2 — at least one yellow (degraded but functional)
#
# Suitable for cron / monitoring; pipe to a log and grep for [FAIL].
#
# Each check prints its status with a fixed prefix, so you can grep:
#   [PASS]  — fully healthy
#   [WARN]  — degraded but probably still working
#   [FAIL]  — broken; needs attention
#   [SKIP]  — not applicable to this install
#
# Codifies all the smoke tests that surfaced organically during
# the test-rig debugging session 2026-04-20.

set -u

CONF="$(cd "$(dirname "$0")/.." && pwd)/confs/main_config.json"
PORT="$(sed -n 's/.*"server_port": *\([0-9][0-9]*\).*/\1/p' "$CONF" 2>/dev/null | head -1)"
PORT="${PORT:-7978}"
while [ $# -gt 0 ]; do
    case "$1" in
        --port) PORT="$2"; shift 2 ;;
        --help|-h)
            sed -n '2,/^$/p' "$0" | sed 's/^# \?//'
            exit 0
            ;;
        *) echo "Unknown arg: $1" >&2; exit 2 ;;
    esac
done

URL="http://127.0.0.1:${PORT}"

# Color codes (fall back to plain if not a TTY)
if [ -t 1 ]; then
    GREEN=$'\033[32m'; YELLOW=$'\033[33m'; RED=$'\033[31m'; RESET=$'\033[0m'; BOLD=$'\033[1m'
else
    GREEN=""; YELLOW=""; RED=""; RESET=""; BOLD=""
fi

PASS_COUNT=0
WARN_COUNT=0
FAIL_COUNT=0

pass() { echo "  ${GREEN}[PASS]${RESET} $*"; PASS_COUNT=$((PASS_COUNT+1)); }
warn() { echo "  ${YELLOW}[WARN]${RESET} $*"; WARN_COUNT=$((WARN_COUNT+1)); }
fail() { echo "  ${RED}[FAIL]${RESET} $*"; FAIL_COUNT=$((FAIL_COUNT+1)); }
skip() { echo "  [SKIP] $*"; }
section() { echo; echo "${BOLD}== $* ==${RESET}"; }

# -------------------------------------------------------------------
# 1. Service running
# -------------------------------------------------------------------
section "1. systemd user unit"
if systemctl --user is-active krevon >/dev/null 2>&1; then
    pass "krevon.service is active"
else
    fail "krevon.service NOT active — try: systemctl --user start krevon"
fi

# -------------------------------------------------------------------
# 2. API reachable + role
# -------------------------------------------------------------------
section "2. API reachable"
SS_JSON=$(curl -fsS -m 5 "${URL}/system/sync-status" 2>/dev/null || echo "")
if [ -z "$SS_JSON" ]; then
    fail "API at ${URL}/system/sync-status not responding"
    ROLE=""
else
    pass "API at ${URL} responding"
    ROLE=$(echo "$SS_JSON" | python3 -c "import json,sys; print(json.load(sys.stdin).get('role',''))" 2>/dev/null)
    [ -n "$ROLE" ] && pass "role: $ROLE" || warn "could not parse role"
fi

# -------------------------------------------------------------------
# 3. Stations loaded
# -------------------------------------------------------------------
section "3. Stations loaded"
STATIONS_JSON=$(curl -fsS -m 5 "${URL}/stations" 2>/dev/null || echo "")
if [ -z "$STATIONS_JSON" ]; then
    fail "could not fetch /stations"
    STATION_COUNT=0
else
    STATION_COUNT=$(echo "$STATIONS_JSON" | python3 -c "import json,sys; print(json.load(sys.stdin).get('count',0))" 2>/dev/null)
    if [ "$STATION_COUNT" -gt 0 ]; then
        pass "$STATION_COUNT station(s) loaded"
    else
        fail "0 stations — sync from master OR add station configs to confs/"
    fi
fi

# -------------------------------------------------------------------
# 4. Schedule NOT exhausted (any standard station within N days of running out?)
# -------------------------------------------------------------------
section "4. Schedule still has runway"
SCHEDULE_WARN_DAYS=2
if [ "$STATION_COUNT" -gt 0 ]; then
    NOW_EPOCH=$(date +%s)
    EXPIRING=$(echo "$STATIONS_JSON" | python3 -c "
import json, sys, urllib.request, datetime
d = json.load(sys.stdin)
url = '${URL}'
warn_secs = ${SCHEDULE_WARN_DAYS} * 86400
now = datetime.datetime.now()
for s in d.get('stations', []):
    conf = s['station_conf']
    if conf.get('network_type', 'standard') != 'standard':
        continue
    name = conf['network_name']
    try:
        from urllib.parse import quote
        rsp = urllib.request.urlopen(f\"{url}/schedules/{quote(name)}\", timeout=5)
        sched = json.load(rsp)
        blocks = sched.get('schedule_blocks', [])
        if not blocks:
            print(f'NONE|{name}|no blocks')
            continue
        last_str = blocks[-1]['start_time']
        last = datetime.datetime.fromisoformat(last_str)
        delta = (last - now).total_seconds()
        if delta < 0:
            print(f'PAST|{name}|expired {-delta/86400:.1f} days ago')
        elif delta < warn_secs:
            print(f'SOON|{name}|{delta/86400:.1f} days left')
        else:
            print(f'OK|{name}|{delta/86400:.1f} days left')
    except Exception as e:
        print(f'ERR|{name}|{e}')
" 2>/dev/null)
    if [ -z "$EXPIRING" ]; then
        skip "no standard stations to check"
    else
        echo "$EXPIRING" | while IFS='|' read -r STATUS NAME MSG; do
            case "$STATUS" in
                OK)   pass "$NAME — $MSG" ;;
                SOON) warn "$NAME — $MSG (extend via portal or /build/schedule/add_time/week/$NAME)" ;;
                PAST) fail "$NAME — $MSG" ;;
                NONE) fail "$NAME — $MSG" ;;
                ERR)  warn "$NAME — could not check ($MSG)" ;;
            esac
        done
    fi
fi

# -------------------------------------------------------------------
# 5. Playback alive (not stuck on a frame)
# -------------------------------------------------------------------
# The player runs mpv inside itself (libmpv), so there is no mpv
# process or /tmp/mpvsocket to look for (those were the old player's;
# clean-install test 2026-12-04: this check failed on every TV). The
# player's own API says where mpv is: GET /player/music/status, read
# twice a couple of seconds apart.
section "5. Playback alive"
if [ "$ROLE" = "master" ]; then
    skip "master role — no playback here"
else
    PT_RESULT=$(PORT="$PORT" python3 - <<'PYEOF' 2>/dev/null
import json, os, time, urllib.request
url = f"http://127.0.0.1:{os.environ['PORT']}/player/music/status"
def get():
    with urllib.request.urlopen(url, timeout=3) as r:
        return json.load(r)
try:
    a = get(); time.sleep(2); b = get()
    if a.get("idle") and b.get("idle"):
        print("IDLE|")
    else:
        print(f"{a.get('time')}|{b.get('time')}")
except Exception as e:
    print(f"ERR|{e}")
PYEOF
)
    PT1=$(echo "$PT_RESULT" | cut -d'|' -f1)
    PT2=$(echo "$PT_RESULT" | cut -d'|' -f2)
    if [ "$PT1" = "ERR" ] || [ -z "$PT1" ]; then
        fail "the player does not answer on port $PORT (${PT2:-no reply}) — is it running?"
    elif [ "$PT1" = "IDLE" ]; then
        pass "player answers; no video playing right now (a web channel such as the Guide, or off the air)"
    elif [ "$PT1" = "$PT2" ]; then
        warn "playback time not advancing (${PT1}) — paused or stuck?"
    else
        pass "video playing (playback time advancing: ${PT1} → ${PT2})"
    fi
fi

# -------------------------------------------------------------------
# 6. Bonjour advertising (so iOS Remote / Studio find this box)
# -------------------------------------------------------------------
# Strategy: the journal is authoritative — if krevon logged
# "Bonjour: advertising" then zeroconf is installed AND working.
# Only check the import if no advertising log (suggests zeroconf
# missing from the venv).
section "6. Bonjour / mDNS advertising"
KREVON_LOG="$(dirname "$CONF")/../runtime/krevon.log"
if journalctl --user -u krevon --no-pager 2>/dev/null | grep -q "Bonjour: advertising"; then
    pass "krevon is advertising via Bonjour (journal confirms)"
elif grep -q "Bonjour: advertising" "$KREVON_LOG" 2>/dev/null; then
    # A player started by hand (not by the service) logs only here.
    pass "krevon is advertising via Bonjour (runtime/krevon.log confirms)"
elif journalctl --user -u krevon --no-pager 2>/dev/null | grep -q "zeroconf.*not installed"; then
    fail "zeroconf NOT installed in venv — Bonjour disabled. Run: cd ~/Krevon && env/bin/pip install zeroconf && systemctl --user restart krevon"
else
    warn "no Bonjour advertising log found — try: systemctl --user restart krevon, then re-run health check"
fi

# -------------------------------------------------------------------
# 7. Kiosk display health (player boxes only — not for headless masters)
# -------------------------------------------------------------------
section "7. Kiosk display health"
if [ -z "${DISPLAY:-}" ]; then
    skip "no DISPLAY env set — likely a headless install (master?)"
else
    # light-locker shouldn't be running on a TV box
    if pgrep light-locker >/dev/null 2>&1; then
        fail "light-locker IS RUNNING — will blank the TV. Run: bash install/disable-kiosk-blanking.sh"
    else
        pass "light-locker not running"
    fi
    # X DPMS should be off
    DPMS_STATE=$(xset q 2>/dev/null | grep -E "DPMS is" | head -1)
    if echo "$DPMS_STATE" | grep -q "Disabled"; then
        pass "X DPMS disabled"
    elif [ -n "$DPMS_STATE" ]; then
        warn "X DPMS state: $DPMS_STATE"
    fi
fi

# -------------------------------------------------------------------
# 8. Recent sync (player only)
# -------------------------------------------------------------------
section "8. Sync recency (player only)"
if [ "$ROLE" = "player" ]; then
    DB_MTIME=$(echo "$SS_JSON" | python3 -c "import json,sys; print(json.load(sys.stdin).get('local_db_mtime','0'))" 2>/dev/null)
    if [ "$DB_MTIME" = "0" ] || [ -z "$DB_MTIME" ] || [ "$DB_MTIME" = "None" ]; then
        warn "DB has never synced (local_db_mtime null/missing)"
    else
        AGE_HRS=$(python3 -c "import time; print(int((time.time()-${DB_MTIME})/3600))" 2>/dev/null)
        if [ "$AGE_HRS" -gt 24 ]; then
            warn "last sync was ${AGE_HRS}h ago — sync may be stale"
        else
            pass "last sync was ${AGE_HRS}h ago"
        fi
    fi
else
    skip "not a player box (role=$ROLE)"
fi

# -------------------------------------------------------------------
# Summary
# -------------------------------------------------------------------
echo
echo "${BOLD}== Summary ==${RESET}"
echo "  ${GREEN}pass:${RESET} $PASS_COUNT  ${YELLOW}warn:${RESET} $WARN_COUNT  ${RED}fail:${RESET} $FAIL_COUNT"
if [ "$FAIL_COUNT" -gt 0 ]; then
    echo "  ${RED}${BOLD}STATUS: UNHEALTHY${RESET}"
    exit 1
elif [ "$WARN_COUNT" -gt 0 ]; then
    echo "  ${YELLOW}${BOLD}STATUS: DEGRADED${RESET}"
    exit 2
else
    echo "  ${GREEN}${BOLD}STATUS: HEALTHY${RESET}"
    exit 0
fi
