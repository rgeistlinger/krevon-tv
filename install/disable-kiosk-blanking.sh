#!/usr/bin/env bash
#
# Disable every layer of screen blanking on a Linux desktop, so a
# Krevon player box used as a TV never goes dark while
# playing.
#
# DO NOT run on a desktop you actually want to lock the screen on.
# This is a kiosk-mode setup. Reversing it requires re-enabling
# each layer manually (gsettings, xfconf, autostart files).
#
# WHY THIS EXISTS: Linux desktops have *multiple* independent
# blanking layers, and disabling one doesn't disable the others.
# A kiosk player install needs ALL of them off, because any one of
# them WILL fire eventually and the TV goes dark while mpv keeps
# happily decoding.
#
# Layers handled below (each can blank the screen on its own
# timer regardless of the others):
#
#   1. xset DPMS / screensaver        (X11 native — also session-only)
#   2. xfce4-power-manager DPMS       (XFCE-specific, persistent)
#   3. Cinnamon idle-delay            (Cinnamon-only — gsettings)
#   4. light-locker                   (XFCE's screen lock daemon —
#                                      has its OWN ~5min timer that
#                                      ignores everything above. The
#                                      one that bit us hardest in the
#                                      living-room test 2026-04-20)
#   5. xscreensaver                   (legacy — kill if installed)
#   6. ~/.xprofile                    (re-applies xset on every X
#                                      session start — xset itself
#                                      is session-only)
#   7. swayidle                       (Raspberry Pi OS on labwc: a line
#                                      in ~/.config/labwc/autostart that
#                                      raspi-config's Screen Blanking
#                                      adds; 10 min, then wlopm --off)
#
# Run AS THE USER who'll be running krevon (not as root — most of
# this targets ~/.config and the user-session dbus). A few sudo
# steps for global state.
#
# Usage:
#   bash install/disable-kiosk-blanking.sh

set -e

if [ "$EUID" -eq 0 ]; then
    echo "WARN: running as root. Most of this script targets the desktop"
    echo "user's settings, not root's. You probably want to re-run as"
    echo "the user who'll run Krevon."
    echo
fi

# ---------------------------------------------------------------------
# Layer 1: xset (session-only, harmless if X isn't running)
# ---------------------------------------------------------------------
echo "[1/7] xset (X11 native DPMS / screensaver)..."
if [ -n "$DISPLAY" ]; then
    xset s off 2>/dev/null || true
    xset s noblank 2>/dev/null || true
    xset -dpms 2>/dev/null || true
    echo "      → applied (this session only — see step 6 for persistence)"
else
    echo "      → no DISPLAY set; skipping live apply (step 6 still persists)"
fi

# ---------------------------------------------------------------------
# Layer 2: xfce4-power-manager (XFCE only)
# ---------------------------------------------------------------------
echo "[2/7] xfce4-power-manager (XFCE)..."
if command -v xfconf-query >/dev/null 2>&1; then
    xfconf-query -c xfce4-power-manager -p /xfce4-power-manager/dpms-enabled        -s false  2>/dev/null || true
    xfconf-query -c xfce4-power-manager -p /xfce4-power-manager/blank-on-ac         -s 0      2>/dev/null || true
    xfconf-query -c xfce4-power-manager -p /xfce4-power-manager/dpms-on-ac-off      -s 0      2>/dev/null || true
    xfconf-query -c xfce4-power-manager -p /xfce4-power-manager/dpms-on-ac-sleep    -s 0      2>/dev/null || true
    echo "      → DPMS disabled, AC-blank disabled (persistent)"
else
    echo "      → xfconf-query not found; skipping (not XFCE? OK)"
fi

# ---------------------------------------------------------------------
# Layer 3: Cinnamon idle-delay (Cinnamon only)
# ---------------------------------------------------------------------
echo "[3/7] Cinnamon idle-delay..."
if gsettings list-schemas 2>/dev/null | grep -q "^org.cinnamon.desktop.session$"; then
    gsettings set org.cinnamon.desktop.session    idle-delay     0     2>/dev/null || true
    gsettings set org.cinnamon.desktop.screensaver lock-enabled  false 2>/dev/null || true
    echo "      → Cinnamon idle disabled, screensaver lock disabled"
else
    echo "      → Cinnamon schema not present; skipping (not Cinnamon? OK)"
fi

# ---------------------------------------------------------------------
# Layer 4: light-locker (XFCE Mint default — the worst offender)
# ---------------------------------------------------------------------
echo "[4/7] light-locker..."
if pgrep light-locker >/dev/null 2>&1; then
    pkill light-locker 2>/dev/null || true
    echo "      → killed running light-locker"
fi
if [ -f /etc/xdg/autostart/light-locker.desktop ]; then
    mkdir -p ~/.config/autostart
    cp /etc/xdg/autostart/light-locker.desktop ~/.config/autostart/light-locker.desktop
    # Append override flags so the desktop session honors "off" for this user.
    if ! grep -q "^Hidden=true" ~/.config/autostart/light-locker.desktop; then
        echo "Hidden=true"                       >> ~/.config/autostart/light-locker.desktop
        echo "X-GNOME-Autostart-enabled=false"   >> ~/.config/autostart/light-locker.desktop
    fi
    echo "      → autostart override written (won't relaunch on next login)"
else
    echo "      → /etc/xdg/autostart/light-locker.desktop not found; nothing to disable"
fi

# ---------------------------------------------------------------------
# Layer 5: xscreensaver (legacy, sometimes installed by Mint)
# ---------------------------------------------------------------------
echo "[5/7] xscreensaver..."
if pgrep xscreensaver >/dev/null 2>&1; then
    pkill xscreensaver 2>/dev/null || true
    echo "      → killed running xscreensaver"
else
    echo "      → not running; skipping"
fi

# ---------------------------------------------------------------------
# Layer 6: ~/.xprofile — make xset persistent across X sessions
# ---------------------------------------------------------------------
echo "[6/7] ~/.xprofile (persist xset across logins)..."
XPROFILE="$HOME/.xprofile"
MARKER="# krevon-kiosk-blanking-disable"
if [ ! -f "$XPROFILE" ] || ! grep -q "$MARKER" "$XPROFILE"; then
    cat >> "$XPROFILE" << EOF

$MARKER
# Added by install/disable-kiosk-blanking.sh — keep display alive on
# every X session start. xset settings are session-only otherwise.
xset s off       2>/dev/null || true
xset s noblank   2>/dev/null || true
xset -dpms       2>/dev/null || true
EOF
    chmod +x "$XPROFILE"
    echo "      → appended to $XPROFILE"
else
    echo "      → $XPROFILE already has krevon entry; skipping"
fi

# -------------------------------------------------------------------
# 7. swayidle (Raspberry Pi OS on labwc)
# -------------------------------------------------------------------
# Raspberry Pi OS's labwc desktop blanks the screen with one line in
# ~/.config/labwc/autostart: raspi-config's "Screen Blanking" adds it
# when turned on and deletes it when turned off. Do the same as "off".
# None of the steps above touch it (Raspberry Pi test, 2026-12-04).
echo "[7/7] swayidle (Raspberry Pi OS / labwc)..."
LABWC_AUTOSTART="$HOME/.config/labwc/autostart"
if [ -f "$LABWC_AUTOSTART" ] && grep -q swayidle "$LABWC_AUTOSTART"; then
    sed -i '/swayidle/d' "$LABWC_AUTOSTART"
    echo "      → removed from $LABWC_AUTOSTART (persistent)"
else
    echo "      → not in ~/.config/labwc/autostart; nothing to disable"
fi
if pgrep -x swayidle >/dev/null 2>&1; then
    pkill -x swayidle || true
    echo "      → stopped the running swayidle (this session)"
fi

echo
echo "Done. All known blanking layers disabled. Verify by:"
echo "  - leaving the desktop idle for ~30 min"
echo "  - playing a long video and walking away"
echo
echo "If the screen still blanks after that, suspects in order:"
echo "  - HDMI cable / port (try another)"
echo "  - GPU power saving (intel_pstate, panel self-refresh)"
echo "  - Another DE-specific layer not handled here — file an issue"
