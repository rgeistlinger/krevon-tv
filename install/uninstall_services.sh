#!/usr/bin/bash
# Removes what install/install_services.sh set up: stops and disables the
# player's systemd user service, deletes its unit file and Krevon's
# hang-watchdog drop-in, and reloads systemd. krevon-osd.service, which
# older installs had, goes the same way. Drop-ins of your own and
# lingering are left as they are.
#
#   bash install/uninstall_services.sh

c_ok=$'\033[0;32m'; c_step=$'\033[0;34m'; c_head=$'\033[0;36m'
c_note=$'\033[0;35m'; c_off=$'\033[0m'

step() { echo -e "${c_step}[→]${c_off} $*"; }
ok()   { echo -e "${c_ok}[✓]${c_off} $*"; }
note() { echo -e "${c_note}[!]${c_off} $*"; }
rule() { echo -e "${c_head}════════════════════════════════════════════════${c_off}"; }

unit_dir="$HOME/.config/systemd/user"
units=(krevon.service krevon-osd.service)
watchdog="krevon.service.d/50-krevon-watchdog.conf"

echo ""
rule
echo -e "${c_note}Uninstalling Krevon systemd user services${c_off}"
rule
echo ""

step "Stopping services..."
for unit in "${units[@]}"; do
    if systemctl --user is-active --quiet "$unit"; then
        systemctl --user stop "$unit"
        ok "Stopped $unit"
    else
        step "$unit is not running"
    fi
done

echo ""
step "Disabling services..."
for unit in "${units[@]}"; do
    if systemctl --user is-enabled --quiet "$unit" 2>/dev/null; then
        systemctl --user disable "$unit"
        ok "Disabled $unit"
    else
        step "$unit is not enabled"
    fi
done

echo ""
step "Removing service files..."
for unit in "${units[@]}"; do
    if [ -f "$unit_dir/$unit" ]; then
        rm "$unit_dir/$unit"
        ok "Removed $unit"
    else
        step "$unit file not found"
    fi
done
# The folder goes too, unless a drop-in of yours is still in it.
if [ -f "$unit_dir/$watchdog" ]; then
    rm "$unit_dir/$watchdog"
    rmdir "$(dirname "$unit_dir/$watchdog")" 2>/dev/null || true
    ok "Removed $watchdog"
fi

# The desktop autostart entry install_services.sh adds (2026-12-04).
autostart="${XDG_CONFIG_HOME:-$HOME/.config}/autostart/krevon-player.desktop"
if [ -f "$autostart" ]; then
    rm "$autostart"
    ok "Removed the desktop autostart entry"
fi

echo ""
step "Reloading systemd daemon..."
systemctl --user daemon-reload
ok "Daemon reloaded"

echo ""
note "Note: User lingering was NOT disabled."
echo -e "       If you want to disable it, run: ${c_head}loginctl disable-linger $USER${c_off}"

echo ""
rule
echo -e "${c_ok}✓ Services uninstalled successfully!${c_off}"
rule
echo ""
