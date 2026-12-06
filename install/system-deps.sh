#!/usr/bin/env bash
#
# Install the apt packages Krevon needs (Debian / Ubuntu /
# Linux Mint). Designed to be safe to re-run.
#
# This is the CURATED package list. Specifically, the things below
# are intentionally absent because they break audio:
#
#   libmpv-dev   — pulls libjack-dev as a transitive dep, which on
#                  Ubuntu 24.04 / Mint 22 swaps libjack-jackd2-0
#                  out for libjack0. That swap breaks PipeWire HDMI
#                  audio routing — symptom is the TV losing HDMI
#                  signal every few minutes while playing video.
#                  python-mpv loads the libmpv library directly, so
#                  we never need the dev headers anyway. What it does
#                  need is the library itself — libmpv2 (or libmpv1 on
#                  older releases), installed below. That package is
#                  content with the libjack-jackd2-0 already there and
#                  does not swap it (checked on Ubuntu 24.04); the
#                  script asks apt before installing anything and stops
#                  if a swap is planned.
#   ffmpeg (cli) — mpv has libav* baked in. The cli adds nothing
#                  Krevon uses and still pulls in non-trivial deps.
#
# Discovered the hard way during the living-room test rig install
# 2026-04-20. See linux_player_clean_install.md memory file for
# the full debug log.
#
# Usage:
#   sudo bash install/system-deps.sh

set -e

if [ "$EUID" -ne 0 ]; then
    echo "ERROR: must run as root (use 'sudo bash install/system-deps.sh')"
    exit 1
fi

if ! command -v apt-get >/dev/null 2>&1; then
    echo "ERROR: this script targets Debian/Ubuntu/Mint (apt-get not found)."
    echo "On other distros, install equivalents of: python3-venv, mpv, the"
    echo "libmpv shared library (libmpv.so) and NSS (libnss3)"
    echo "(do NOT install libmpv-dev — see comment in this script)"
    exit 1
fi

echo "Updating package index..."
apt-get update -qq

# The libmpv shared library (release review 2026-11-28). The player does
# 'import mpv' (python-mpv), which loads libmpv.so; the 'mpv' package is
# the standalone program and does not bring the library with it, so a
# clean Ubuntu 24.04 / Debian 12 box stopped at
# "OSError: Cannot find libmpv in the usual places". The package is
# libmpv2 on Ubuntu 24.04 / Mint 22 / Debian 12 and later, libmpv1 on
# Ubuntu 22.04 / Mint 21. This is the runtime library only — never
# libmpv-dev (see the top of this script).
has_candidate() {
    LC_ALL=C apt-cache policy "$1" 2>/dev/null | grep -q '^ *Candidate: [^(]'
}
LIBMPV=""
for candidate in libmpv2 libmpv1; do
    if has_candidate "$candidate"; then
        LIBMPV="$candidate"
        break
    fi
done
if [ -z "$LIBMPV" ]; then
    echo
    echo "ERROR: this system's package repositories have neither libmpv2 nor"
    echo "       libmpv1. Krevon's player cannot start without the libmpv shared"
    echo "       library. On Ubuntu, enable the 'universe' repository"
    echo "       (sudo add-apt-repository universe) and run this script again."
    echo "       Nothing was installed."
    exit 1
fi

# The X11 libraries Qt's window plugin and its built-in web pages load.
# A desktop install already has them; a minimal one (Debian netinst, a
# container) does not, and the player then dies at start with
# "libXdamage.so.1: cannot open shared object file" (clean-install test,
# 2026-11-28). Same names on Debian 12, Ubuntu 22.04/24.04 and Mint.
X11_LIBS="libxdamage1 libxcb-icccm4 libxcb-keysyms1 libxcb-xkb1 libxkbcommon-x11-0"
# Qt's built-in browser (QtWebEngine) loads libminizip from the system on
# ARM (aarch64): without it the player stops at start with "libminizip.so.1:
# cannot open shared object file" (ARM test, Ubuntu 26.04, 2026-12-04). The
# package is libminizip1t64 on Ubuntu 24.04+ / Debian 13, libminizip1 before.
MINIZIP=""
for candidate in libminizip1t64 libminizip1; do
    if has_candidate "$candidate"; then
        MINIZIP="$candidate"
        break
    fi
done

PACKAGES="python3-venv python3-dev build-essential libxcb-cursor0 $X11_LIBS mpv $LIBMPV libnss3 $MINIZIP avahi-utils curl"

# HDMI audio guard: refuse rather than let apt swap libjack-jackd2-0 out
# (the libmpv-dev failure described at the top). Asked of apt itself, as
# a dry run, before anything is installed.
if LC_ALL=C apt-get install -s $PACKAGES 2>/dev/null | grep -q '^Remv libjack-jackd2-0'; then
    echo
    echo "ERROR: installing these packages would remove libjack-jackd2-0, which"
    echo "       breaks HDMI audio (the TV loses its signal every few minutes)."
    echo "       Nothing was installed. Run 'apt-get install -s $PACKAGES'"
    echo "       to see which package asks for the swap."
    exit 1
fi

echo
echo "Installing Krevon system dependencies..."
echo "  - python3-venv     (for the local virtualenv)"
echo "  - python3-dev      (headers — evdev's C extension compiles against these)"
echo "  - build-essential  (gcc/make — evdev has no wheel, builds from sdist)"
echo "  - libxcb-cursor0   (Qt 6.5+ xcb platform plugin fails to load without it)"
echo "  - $X11_LIBS"
echo "                     (X11 libraries Qt needs; already present on a desktop install)"
echo "  - mpv              (the mpv program; the TV itself plays through libmpv, next line)"
echo "  - $LIBMPV          (the libmpv library the player loads; not libmpv-dev)"
echo "  - libnss3          (the built-in web pages — QtWebEngine — need it)"
if [ -n "$MINIZIP" ]; then
    echo "  - $MINIZIP   (the built-in web pages need it on ARM)"
fi
echo "  - avahi-utils      (finds the Krevon server on the network during setup)"
echo "  - curl             (install/health-check.sh asks the player and server with it)"
echo

apt-get install -y $PACKAGES

# The remote: the player reads a SofaBaton or FLIRC itself (the remote bridge
# runs inside it, 2026-12-04), which needs the desktop user in the input
# group. This script already runs with sudo, so it is done here instead of a
# second step. Takes effect at the next login.
REMOTE_USER="${SUDO_USER:-}"
if [ -n "$REMOTE_USER" ] && [ "$REMOTE_USER" != "root" ] && getent group input >/dev/null; then
    if id -nG "$REMOTE_USER" | tr ' ' '\n' | grep -qx input; then
        echo "$REMOTE_USER is in the input group already (remote controls)."
    elif usermod -a -G input "$REMOTE_USER"; then
        echo "Added $REMOTE_USER to the input group, for remote controls (from the next login)."
    else
        echo "Could not add $REMOTE_USER to the input group; a SofaBaton or FLIRC remote will not work until it is."
    fi
fi

echo
echo "Done. NOT installed (intentionally):"
echo "  - libmpv-dev    (would silently break HDMI audio — see script comment)"
echo "  - ffmpeg cli    (mpv has libav* baked in)"
echo
echo "Next: run bash install.sh to set up the Python venv + runtime dirs."
