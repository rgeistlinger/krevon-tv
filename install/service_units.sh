#!/usr/bin/env bash
# The player's hang watchdog is delivered as a systemd drop-in that Krevon
# owns:
#
#   ~/.config/systemd/user/krevon.service.d/50-krevon-watchdog.conf
#
# rendered from install/systemd/krevon.service.d/50-krevon-watchdog.conf.template
# (__INSTALL_DIR__ -> the install folder). The unit file itself,
# krevon.service, is NEVER read, rewritten or replaced here: people tune it
# (their own start script, graphics flags, drop-ins of their own), and an
# update must leave all of that exactly as it is.
#
# Sourced by install_services.sh and update.sh — not run by itself.
# (uninstall_services.sh removes the same file.)
#
#   krevon_sync_watchdog_dropin <install-dir>
#
# Does nothing unless krevon.service is installed. Brings the drop-in in
# line with <install-dir>'s template; a version that has no template (an
# older one, after going back) has its drop-in removed, because that
# player would never tell systemd it is up. Already in line: nothing
# happens at all — no reload, no restart.
#
# When the drop-in does change and the player is running, the player is
# stopped BEFORE systemd reloads and started again after. A reload makes
# WatchdogSec= apply at once to the process that is already running — one
# that was started without it and is not reporting — so systemd would
# take it for hung, stop it, and the next start would wrongly say "stopped
# by the hang watchdog". (Type= only applies from the next start anyway.)
#
# Results, for the caller:
#   KREVON_DROPIN_CHANGED     "", "installed" or "removed"
#   KREVON_PLAYER_RESTARTED   1 if the player was stopped and started here
# Returns 1 if the file could not be written, systemd did not reload, or
# the player did not start again (a message says which).

KREVON_WATCHDOG_DROPIN="krevon.service.d/50-krevon-watchdog.conf"

krevon_sync_watchdog_dropin() {
    local install_dir="$1"
    local unit_dir="$HOME/.config/systemd/user"
    local template="$install_dir/install/systemd/$KREVON_WATCHDOG_DROPIN.template"
    local dropin="$unit_dir/$KREVON_WATCHDOG_DROPIN"
    local new="" state was_running=0 rc=0

    KREVON_DROPIN_CHANGED=""
    KREVON_PLAYER_RESTARTED=0

    [ -f "$unit_dir/krevon.service" ] || return 0

    if [ -f "$template" ]; then
        mkdir -p "$(dirname "$dropin")" || return 1
        # Rendered next to its destination, so the final step is a rename.
        # systemd only reads *.conf there.
        new="$dropin.new.$$"
        if ! sed "s|__INSTALL_DIR__|$install_dir|g" "$template" > "$new"; then
            echo "Could not write $new" >&2
            rm -f "$new"
            return 1
        fi
        if [ -f "$dropin" ] && cmp -s "$new" "$dropin"; then
            rm -f "$new"
            return 0
        fi
    elif [ ! -f "$dropin" ]; then
        return 0
    fi

    state="$(systemctl --user is-active krevon.service 2>/dev/null || true)"
    case "$state" in
        active|activating|reloading)
            was_running=1
            systemctl --user stop krevon.service || true
            ;;
    esac

    if [ -n "$new" ]; then
        if mv -f "$new" "$dropin"; then
            KREVON_DROPIN_CHANGED="installed"
        else
            echo "Could not write $dropin" >&2
            rm -f "$new"
            rc=1
        fi
    else
        if rm -f "$dropin"; then
            KREVON_DROPIN_CHANGED="removed"
            rmdir "$(dirname "$dropin")" 2>/dev/null || true
        else
            rc=1
        fi
    fi

    if ! systemctl --user daemon-reload; then
        echo "systemd did not reload its units (systemctl --user daemon-reload failed)." >&2
        rc=1
    fi

    if [ "$was_running" -eq 1 ]; then
        if systemctl --user start krevon.service; then
            KREVON_PLAYER_RESTARTED=1
        else
            echo "The player did not start again. Look at: journalctl --user -u krevon -e" >&2
            rc=1
        fi
    fi
    return $rc
}
