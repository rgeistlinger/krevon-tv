#!/bin/bash
# install.sh — set up the remote bridge (SofaBaton / FLIRC) on a Linux player.
#
#   bash linux/sofabaton_u2_bridge/install.sh           # install / repair
#   bash linux/sofabaton_u2_bridge/install.sh --check   # report only, change nothing
#
# Run as the user the player runs as (NOT with sudo — it asks for sudo
# itself, once, only if you aren't in the `input` group yet). Safe to
# re-run: every step checks before it changes anything.
#
# Why this exists: on a 2026-06-15 clean install, a Linux player came up
# fine and the paired remote did nothing — the three manual pieces below
# were a runbook step a human skipped. The player also warns at boot when
# a remote is paired but this bridge isn't running (krevon/remote_bridge_check.py).
#
# What it does:
#   1. python-evdev into the player's venv (build deps: install/system-deps.sh)
#   2. the user into the `input` group (the bridge must open + grab the remote)
#   3. the systemd --user unit, enabled
#   4. linger, so the bridge starts at boot before anyone logs in
set -u

CHECK=0
[ "${1:-}" = "--check" ] && CHECK=1

HERE="$(cd "$(dirname "$0")" && pwd)"
# KREVON_DIR overrides where the player lives (default: this checkout).
REPO="${KREVON_DIR:-$(cd "$HERE/../.." && pwd)}"
PY="$REPO/env/bin/python3"
UNIT="sofabaton-u2-bridge.service"
UNIT_SRC="$REPO/linux/sofabaton_u2_bridge/$UNIT"
UNIT_DIR="$HOME/.config/systemd/user"
ME="$(id -un)"
TODO=0
NEED_REBOOT=0

say()  { echo "  $*"; }
ok()   { echo "  ok    $*"; }
miss() { echo "  MISSING  $*"; TODO=$((TODO + 1)); }

if [ "$(id -u)" -eq 0 ]; then
    echo "ERROR: run this as the player's user, not root (no sudo)."
    exit 1
fi
if [ "$REPO" != "$HOME/Krevon" ]; then
    echo "ERROR: the bridge's systemd unit expects the player at ~/Krevon;"
    echo "       this checkout is at $REPO."
    exit 1
fi
if [ ! -x "$PY" ]; then
    echo "ERROR: no player venv at $REPO/env — run ./install.sh first."
    exit 1
fi

echo "Remote bridge — $([ $CHECK -eq 1 ] && echo check || echo install) on $(hostname) as $ME"

# 1. evdev in the venv. (evdev has no __version__ — import is the test.)
if "$PY" -c "import evdev" 2>/dev/null; then
    ok "python-evdev in the player venv"
elif [ $CHECK -eq 1 ]; then
    miss "python-evdev in the player venv"
else
    say "installing python-evdev into the player venv…"
    if "$PY" -m pip install -q evdev && "$PY" -c "import evdev" 2>/dev/null; then
        ok "python-evdev installed"
    else
        echo "ERROR: evdev failed to build. Run: sudo bash install/system-deps.sh"
        exit 1
    fi
fi

# 2. input group.
if id -nG "$ME" | tr ' ' '\n' | grep -qx input; then
    ok "$ME is in the input group"
    # In the group on disk — but does the thing that STARTS the bridge
    # have it? That's the systemd user manager, whose groups were fixed
    # when it started; with linger it outlives a log-out, so a fresh
    # login shell can have the group while the bridge still can't open
    # the remote (the old check looked at this shell and said "Done").
    MGR_PID="$(pgrep -u "$ME" -x systemd | head -1)"
    INPUT_GID="$(getent group input | cut -d: -f3)"
    if [ -n "$MGR_PID" ] && [ -n "$INPUT_GID" ] && [ -r "/proc/$MGR_PID/status" ]; then
        if ! grep '^Groups:' "/proc/$MGR_PID/status" | tr '\t ' '\n\n' | grep -qx "$INPUT_GID"; then
            NEED_REBOOT=1
            say "(added earlier — the bridge only gets it after a reboot)"
        fi
    elif ! id -nG | tr ' ' '\n' | grep -qx input; then
        NEED_REBOOT=1
        say "(added earlier — takes effect after a reboot)"
    fi
elif [ $CHECK -eq 1 ]; then
    miss "$ME in the input group"
else
    say "adding $ME to the input group (sudo will ask for your password)…"
    if sudo usermod -a -G input "$ME"; then
        ok "$ME added to the input group"
        NEED_REBOOT=1
    else
        echo "ERROR: could not add $ME to the input group."
        exit 1
    fi
fi

# 3. systemd --user unit.
if [ "$(readlink -f "$UNIT_DIR/$UNIT" 2>/dev/null)" = "$UNIT_SRC" ]; then
    ok "bridge unit linked"
elif [ $CHECK -eq 1 ]; then
    miss "bridge unit linked in $UNIT_DIR"
else
    mkdir -p "$UNIT_DIR"
    ln -sf "$UNIT_SRC" "$UNIT_DIR/$UNIT"
    systemctl --user daemon-reload
    ok "bridge unit linked"
fi
if systemctl --user is-enabled "$UNIT" >/dev/null 2>&1; then
    ok "bridge unit enabled"
elif [ $CHECK -eq 1 ]; then
    miss "bridge unit enabled"
else
    systemctl --user daemon-reload
    systemctl --user enable "$UNIT" >/dev/null 2>&1 && ok "bridge unit enabled" \
        || { echo "ERROR: could not enable $UNIT"; exit 1; }
fi

# 4. linger — the bridge runs at boot, before any login.
if [ "$(loginctl show-user "$ME" -p Linger --value 2>/dev/null)" = "yes" ]; then
    ok "linger on (bridge starts at boot)"
elif [ $CHECK -eq 1 ]; then
    miss "linger (bridge would only start after a login)"
else
    if loginctl enable-linger "$ME" 2>/dev/null || sudo loginctl enable-linger "$ME"; then
        ok "linger on (bridge starts at boot)"
    else
        echo "ERROR: could not enable linger for $ME"
        exit 1
    fi
fi

echo
if [ $CHECK -eq 1 ]; then
    STATE="$(systemctl --user is-active "$UNIT" 2>/dev/null)"
    say "bridge service is: ${STATE:-unknown}"
    if [ $TODO -eq 0 ] && [ $NEED_REBOOT -eq 1 ]; then
        echo "All four pieces are in place, but the bridge needs a REBOOT to get the input group."
        exit 2
    elif [ $TODO -eq 0 ]; then
        echo "All four pieces are in place."
    else
        echo "$TODO piece(s) missing — run: bash linux/sofabaton_u2_bridge/install.sh"
    fi
    exit $([ $TODO -eq 0 ] && echo 0 || echo 2)
fi

if [ $NEED_REBOOT -eq 1 ]; then
    echo "Done. REBOOT NOW — the input group only reaches the bridge after a reboot."
    echo "After the reboot:  systemctl --user is-active $UNIT   → active"
else
    systemctl --user restart "$UNIT" 2>/dev/null
    sleep 2
    STATE="$(systemctl --user is-active "$UNIT" 2>/dev/null)"
    # "activating" is fine: the bridge waits for a remote that is asleep.
    case "$STATE" in
        active|activating)
            echo "Done. Bridge service is: $STATE" ;;
        *)
            echo "The pieces are installed but the bridge is NOT running (${STATE:-unknown})."
            echo "See why:  journalctl --user -u $UNIT -n 30 --no-pager"
            exit 1 ;;
    esac
fi
echo "Pair the remote over Bluetooth if you haven't (it shows up as two input devices)."
echo "A remote that was asleep at a cold boot connects on its first button press."
