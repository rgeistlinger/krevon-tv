#!/usr/bin/bash
# Installs the player as a systemd user service, so it starts by itself.
#
#   bash install/install_services.sh
#
# Writes every install/systemd/*.template into ~/.config/systemd/user/
# (with __INSTALL_DIR__ set to this Krevon folder), adds the hang-watchdog
# drop-in (install/service_units.sh), asks whether to enable krevon.service
# and, if so, enables it, adds a desktop autostart entry that starts it, and
# turns on lingering for your user. Nothing is started here: the service
# starts at the next desktop login, or with `systemctl --user start krevon`.
# docs/install-player.md, "Autostart".
#
# Run again after an update, it brings an older install's enable links in
# line: krevon.service used to be wanted by default.target (so lingering
# started it at boot, before X); it is now started by the desktop session.

c_ok=$'\033[0;32m'; c_step=$'\033[0;34m'; c_head=$'\033[0;36m'
c_note=$'\033[0;35m'; c_off=$'\033[0m'

step() { echo -e "${c_step}[→]${c_off} $*"; }
ok()   { echo -e "${c_ok}[✓]${c_off} $*"; }
note() { echo -e "${c_note}[!]${c_off} $*"; }
rule() { echo -e "${c_head}════════════════════════════════════════════════${c_off}"; }

echo ""
rule
echo -e "${c_step}Installing Krevon systemd user services${c_off}"
rule
echo ""

krevon_dir="$(cd "$(dirname "$0")/.." && pwd)"
unit_dir="$HOME/.config/systemd/user"
step "Krevon installation directory: ${c_ok}$krevon_dir${c_off}"

if [ -d "$unit_dir" ]; then
    ok "Systemd user directory exists"
else
    step "Creating systemd user directory..."
    mkdir -p "$unit_dir"
    ok "Created $unit_dir"
fi

# ---- Unit files ---------------------------------------------------------------

echo ""
step "Installing service files..."
# The folder as a sed replacement: "&", "|" and "\" would otherwise be
# read by sed itself.
krevon_dir_sed="$(printf '%s' "$krevon_dir" | sed 's/[&|\\]/\\&/g')"
for template in "$krevon_dir"/install/systemd/*.template; do
    [ -f "$template" ] || continue
    unit="$(basename "$template" .template)"
    sed "s|__INSTALL_DIR__|$krevon_dir_sed|g" "$template" > "$unit_dir/$unit"
    ok "Installed $unit"
done

# The hang watchdog: a drop-in beside krevon.service, kept by the same
# function install/update.sh uses.
# shellcheck source=install/service_units.sh
. "$krevon_dir/install/service_units.sh"
if krevon_sync_watchdog_dropin "$krevon_dir"; then
    [ -z "$KREVON_DROPIN_CHANGED" ] || ok "Installed $KREVON_WATCHDOG_DROPIN (hang watchdog)"
else
    note "The hang watchdog settings could not be installed — see the message above."
fi

echo ""
step "Reloading systemd daemon..."
systemctl --user daemon-reload
ok "Daemon reloaded"

# ---- Which services ---------------------------------------------------------------

echo ""
echo -e "${c_head}Select which services to enable:${c_off}"
echo ""
chosen=()
echo -e "${c_step}Krevon Player${c_off} - Main content playback service (core functionality)"
read -r -p "Enable krevon.service? (Y/n): " answer
case "$answer" in
    [Nn]) ;;
    *) chosen+=("krevon.service") ;;
esac

if [ "${#chosen[@]}" -eq 0 ]; then
    echo ""
    note "No services selected for installation."
    step "You can run this script again later to install services."
    exit 0
fi

echo ""
step "Enabling services to start on next login..."
for unit in "${chosen[@]}"; do
    # reenable: drops the links an older unit file made (default.target)
    # and makes the ones this one asks for (graphical-session.target).
    rm -f "$unit_dir/default.target.wants/$unit"
    systemctl --user reenable "$unit"
    ok "Enabled $unit"
done

# Cinnamon, XFCE and MATE never start graphical-session.target, so the
# unit's WantedBy= alone would leave the player off there. Every desktop
# runs ~/.config/autostart entries at login; this one starts the service
# (nothing happens when the session already started it).
autostart_dir="${XDG_CONFIG_HOME:-$HOME/.config}/autostart"
mkdir -p "$autostart_dir"
cat > "$autostart_dir/krevon-player.desktop" <<'DESKTOP'
[Desktop Entry]
Type=Application
Name=Krevon Player
Comment=Starts the Krevon Player service when the desktop session begins
Exec=systemctl --user start krevon.service
NoDisplay=true
X-GNOME-Autostart-enabled=true
DESKTOP
ok "Added the desktop autostart entry ($autostart_dir/krevon-player.desktop)"

# Lingering keeps user services running with nobody logged in. Only
# turned on when something was enabled above.
echo ""
step "Enabling user lingering (services will run without active login)..."
loginctl enable-linger "$USER"
ok "Lingering enabled for $USER"

echo ""
rule
echo -e "${c_ok}✓ Services installed successfully!${c_off}"
rule
echo ""
step "Enabled services will start automatically on next login."
step "To start them now, run: ${c_head}systemctl --user start <service-name>${c_off}"
echo ""
step "Useful commands:"
echo -e "  ${c_head}systemctl --user status krevon*${c_off}        - Check status of enabled services"
echo -e "  ${c_head}systemctl --user stop <service>${c_off}      - Stop a specific service"
echo -e "  ${c_head}systemctl --user restart <service>${c_off}   - Restart a specific service"
echo -e "  ${c_head}journalctl --user -u <service> -f${c_off}    - View logs for a service"
echo ""
