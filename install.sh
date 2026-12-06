#!/usr/bin/env bash
# Sets up a Linux player in this folder: a Python virtual environment (env/)
# with the pinned packages, and the runtime/ and catalog/ folders.
# Run it from the Krevon folder, after `sudo bash install/system-deps.sh`:
#
#   bash install.sh
#
# Safe to run again; nothing that already exists is replaced, and your
# configuration is never touched. Exit status: 0 done, 1 the virtual
# environment or the packages could not be set up, 255 no Python found.

c_ok=$'\033[0;32m'; c_step=$'\033[0;34m'; c_head=$'\033[0;36m'
c_title=$'\033[0;35m'; c_bad=$'\033[0;31m'; c_off=$'\033[0m'

step() { echo -e "${c_step}[→]${c_off} $*"; }
ok()   { echo -e "${c_ok}[✓]${c_off} $*"; }
note() { echo -e "${c_title}[!]${c_off} $*"; }
bad()  { echo -e "${c_bad}[✗]${c_off} $*"; }

# The TV runs as you, not root (its service is a user service): run with
# sudo and env/ came out owned by root, so every later update as you
# failed (release review 2026-12-04). Only system-deps.sh needs sudo.
if [ "$(id -u)" -eq 0 ] && [ "${KREVON_ALLOW_ROOT:-0}" != 1 ]; then
    bad "Run this as the user the TV will run as, without sudo."
    bad "(Only 'sudo bash install/system-deps.sh' needs root.)"
    exit 1
fi
rule() { echo -e "${c_head}$1${c_off}"; }

long_rule="═════════════════════════════════════════════════════════════"
short_rule="════════════════════════════════════════════════"

clear
echo ""
rule "$long_rule"
echo -e "${c_title}                         K R E V O N${c_off}"
rule "                      Linux player setup"
rule "$long_rule"
echo ""
echo -e "${c_step}Steps:${c_off}"
echo "  • Set up a Python virtual environment (env/)"
echo "  • Install Krevon's Python packages into it"
echo "  • Create the runtime/ and catalog/ folders"
echo "  • Check that the default media files are there"
echo ""
echo -e "${c_ok}Your existing configuration files will NOT be overwritten.${c_off}"
echo ""
read -r -p "Press Enter to proceed (or Ctrl+C to cancel)... "
echo ""
echo -e "${c_step}Starting installation...${c_off}"
echo ""

# ---- Python -----------------------------------------------------------------

step "Finding python installation..."
python=""
for candidate in python3 python; do
    if type "$candidate" > /dev/null; then
        python=$candidate
        ok "Found $candidate - using that"
        break
    fi
done
if [ -z "$python" ]; then
    bad "Couldn't find python or python3 on the path"
    bad "Please install python and try again"
    exit 255
fi
# The player's Qt (PySide6 6.11) needs Python 3.10 or newer; an older one
# failed later with a pip error that did not say why (release review
# 2026-12-04: Debian 11, Ubuntu 20.04).
if ! "$python" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then
    bad "$("$python" -V 2>&1) is too old: Krevon needs Python 3.10 or newer"
    bad "(Debian 12, Ubuntu 22.04 or newer have it)"
    exit 255
fi
# 64-bit ARM (a Raspberry Pi): the player's Qt (PySide6 6.11) is built for
# glibc 2.39 or newer there. Raspberry Pi OS "bookworm" has 2.36, and pip
# failed later with "no matching distribution" (2026-12-04). Say so now.
if [ "$(uname -m)" = "aarch64" ]; then
    glibc="$("$python" -c 'import platform; print(platform.libc_ver()[1] or "")' 2>/dev/null)"
    if [ -n "$glibc" ] && ! "$python" -c "import sys; v=tuple(int(x) for x in '$glibc'.split('.')[:2]); sys.exit(0 if v >= (2, 39) else 1)"; then
        bad "This system's C library is glibc $glibc; Krevon's player on 64-bit ARM needs 2.39 or newer"
        bad "(Raspberry Pi OS \"trixie\" or newer; Ubuntu 24.04 or newer)"
        exit 255
    fi
fi
step "Moving forward with python :: ${c_ok}$python${c_off}"

# ---- Virtual environment ----------------------------------------------------
# Made everywhere, inside a container as well: every way of starting the
# player runs env/bin/python3, so an install without env/ is no install.

step "Creating python virtual environment..."
"$python" -m venv env
if [ ! -d env ]; then
    bad "Virtual environment failed - python3-venv is missing. Run 'sudo bash install/system-deps.sh' first, then this installer again."
    bad "Exiting with errors."
    exit 1
fi
ok "Virtual environment created - activating it now"
activate=""
for script in env/Scripts/activate env/bin/activate; do   # Windows, then Unix
    if [ -f "$script" ]; then activate=$script; break; fi
done
if [ -z "$activate" ]; then
    bad "Virtual environment does not contain activate script - this is an error"
    bad "Ensure that python3-venv is installed (sudo bash install/system-deps.sh) and run the installer again."
    exit 1
fi
# shellcheck disable=SC1090
source "$activate"

# ---- Packages ---------------------------------------------------------------
# Exactly the versions the tests run against. One package that does not
# install is a player that does not work, so any failure stops here.

echo ""
step "Installing python modules..."
if ! pip install -r install/requirements.txt; then
    echo ""
    bad "Python packages failed to install — see the pip output above."
    bad "Fix the problem and run ./install.sh again."
    exit 1
fi
ok "Python packages installed"

# ---- Folders ----------------------------------------------------------------

echo ""
step "Creating folders..."
if [ -d runtime ]; then
    ok "Runtime folder exists - skipping"
else
    step "Runtime folder doesn't exist, making now"
    mkdir runtime
    ok "Runtime folder created"
fi

# The defaults the player falls back to come with the source, in runtime/.
# This only checks that they arrived.
step "Verifying runtime defaults..."
missing=0
for wanted in standby.png brb.png off_air_pattern.mp4 signoff.mp4 guide_audio/; do
    if [ -e "runtime/$wanted" ]; then
        ok "runtime/$wanted present"
    else
        bad "runtime/$wanted MISSING — repo may be incomplete"
        missing=$((missing + 1))
    fi
done
if [ "$missing" -gt 0 ]; then
    note "$missing runtime default(s) missing. Try re-cloning the repo."
fi

# Where your own Guide pictures go (none come with Krevon).
mkdir -p runtime/guide_images

if [ -f runtime/channel.socket ]; then
    ok "Channel socket already exists - skipping"
else
    touch runtime/channel.socket
    ok "Channel socket created"
fi

if [ -d catalog ]; then
    ok "Catalog folder exists - skipping"
else
    step "Catalog folder doesn't exist, making now"
    mkdir catalog
    ok "Catalog folder created"
fi

# ---- Next steps -------------------------------------------------------------

echo ""
rule "$short_rule"
echo -e "${c_ok}✓ Installation is complete!${c_off}"
rule "$short_rule"
echo ""
step "The documentation is in this folder: ${c_head}README.md${c_off} and ${c_head}docs/${c_off}"
echo -e "       (next steps for a TV: ${c_head}docs/install-player.md${c_off})"
echo ""
# ---- Make this box a TV (2026-12-04) ----------------------------------------
# One question instead of two more commands (Linux should be just as
# easy once it is running as Mac and Windows): start Krevon at login
# (install/install_services.sh), keep the screen on
# (install/disable-kiosk-blanking.sh) and start the player now, which shows
# the setup screen. Asked only at a terminal with a systemd user session;
# KREVON_TV_SETUP=yes or no answers it for a script.
tv_setup="${KREVON_TV_SETUP:-ask}"
if [ "$tv_setup" = "ask" ]; then
    if [ -t 0 ] && command -v systemctl >/dev/null 2>&1 \
            && systemctl --user show-environment >/dev/null 2>&1; then
        echo -e "${c_head}Set this box up as a TV now?${c_off} Krevon starts when you log in, the"
        echo    "screen stays on (screen blanking and the screen lock are turned off), and"
        echo    "the player starts now. Answer n on a computer you also use as a desktop."
        read -r -p "Set up as a TV? (Y/n): " tv_answer || tv_answer=n
        case "$tv_answer" in [Nn]*) tv_setup=no ;; *) tv_setup=yes ;; esac
    else
        tv_setup=no
    fi
fi
if [ "$tv_setup" = "yes" ]; then
    echo ""
    step "Starting Krevon when you log in"
    # A krevon.service that is already there is the owner's (it may be tuned
    # by hand; install/update.sh never changes it either): only enabled.
    if [ -f "${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/krevon.service" ]; then
        systemctl --user enable krevon.service >/dev/null 2>&1 \
            && ok "Autostart was set up already (your krevon.service is left as it is)" \
            || note "systemctl --user enable krevon.service did not work"
    else
        yes | bash install/install_services.sh || note "install/install_services.sh did not finish; run it again by hand"
    fi
    step "Keeping the screen on"
    bash install/disable-kiosk-blanking.sh || note "install/disable-kiosk-blanking.sh did not finish; run it again by hand"
    if pgrep -f "krevon_player_q[t]\.py" >/dev/null 2>&1; then
        step "The player is already running; it starts by itself from the next login."
    elif systemctl --user start krevon.service; then
        ok "The player is starting. Finish setup with the QR code it shows on the screen."
    else
        note "The player did not start: systemctl --user status krevon says why."
    fi
    echo ""
else
    step "To start the player now (it shows the setup screen):"
    echo -e "       ${c_head}env/bin/python3 krevon_player_qt.py${c_off}"
    echo ""
    step "To make this box a TV later (start at login, screen always on):"
    echo -e "       ${c_head}bash install/install_services.sh${c_off}"
    echo -e "       ${c_head}bash install/disable-kiosk-blanking.sh${c_off}"
    echo ""
fi
step "If you skipped system package install, run:"
echo -e "       ${c_head}sudo bash install/system-deps.sh${c_off}"
echo -e "       ${c_step}(curated apt-get list — does NOT install libmpv-dev which"
echo -e "       breaks HDMI audio on some Intel iGPU setups)${c_off}"
echo ""
