"""Boot-time nudge on a Linux player: a remote is paired but the player
cannot read it.

A SofaBaton (Bluetooth) or FLIRC (USB IR) remote shows up as input
devices. Since December 2026 the player reads them itself (the bridge in
linux/sofabaton_u2_bridge/ runs inside it); before, a separate service
did, and this check warned when that service was missing (a 2026-06-15
clean install had a dead remote). Now that warning was wrong on every new
TV (2026-12-05), so the one thing left to check is the one that still
leaves a remote dead: the user isn't in the `input` group, so nothing
may read the devices. One WARNING naming the fix; otherwise silent.
"""
from __future__ import annotations

import logging
import subprocess
import threading
from typing import List, Optional

_log = logging.getLogger("Krevon.remote_bridge")

REMOTE_NAME_MATCHES = ("sofabaton", "flirc")   # same as bridge.py
FIX_HINT = ("cd ~/Krevon && sudo bash install/system-deps.sh, "
            "then log out and in again")


def remote_names(devices_text: str) -> List[str]:
    """Names of remote input devices in /proc/bus/input/devices text
    (world-readable — no evdev module or input group needed)."""
    out = []
    for line in devices_text.splitlines():
        if line.startswith("N: Name="):
            name = line[len("N: Name="):].strip().strip('"')
            if any(m in name.lower() for m in REMOTE_NAME_MATCHES) \
                    and name not in out:
                out.append(name)
    return out


def paired_remote_names(bluetoothctl_text: str) -> List[str]:
    """Remotes in `bluetoothctl devices` output ("Device AA:BB:… Name").
    A Bluetooth remote sleeps between presses and its input devices
    vanish with it, but it stays in this list once paired."""
    out = []
    for line in bluetoothctl_text.splitlines():
        parts = line.strip().split(" ", 2)
        if len(parts) == 3 and parts[0] == "Device" \
                and any(m in parts[2].lower() for m in REMOTE_NAME_MATCHES) \
                and parts[2] not in out:
            out.append(parts[2])
    return out


def _paired_text() -> str:
    try:
        r = subprocess.run(["bluetoothctl", "devices"], capture_output=True,
                           text=True, timeout=8)
        return r.stdout or ""
    except Exception:  # noqa: BLE001 — no bluetooth on this box
        return ""


def _in_input_group() -> bool:
    """May this user read input devices? (As bridge.py checks.)"""
    try:
        import grp
        import os
        gid = grp.getgrnam("input").gr_gid
    except (ImportError, KeyError):
        return True          # not Linux, or no such group: nothing to say
    return gid in os.getgroups() or os.getegid() == gid


def problem(devices_text: Optional[str] = None,
            in_group: Optional[bool] = None,
            paired_text: Optional[str] = None) -> Optional[str]:
    """The warning text when a remote is connected or paired and this
    user may not read it, else None."""
    if devices_text is None:
        try:
            with open("/proc/bus/input/devices", "r", errors="ignore") as f:
                devices_text = f.read()
        except OSError:
            return None            # not Linux / unreadable: nothing to say
    names = remote_names(devices_text)
    connected = bool(names)
    if not names:
        names = paired_remote_names(
            _paired_text() if paired_text is None else paired_text)
    if not names:
        return None
    if (_in_input_group() if in_group is None else in_group):
        return None
    return (f"remote '{names[0]}' is "
            f"{'connected' if connected else 'paired'} but this user is not "
            f"in the input group, so the player can't read it and its "
            f"buttons do nothing. Fix: {FIX_HINT}")


def check_later(delay_seconds: float = 90.0) -> None:
    """Run the check once, after Bluetooth has had time to bring the
    remote up on a cold boot."""
    def _run():
        try:
            msg = problem()
            if msg:
                _log.warning(msg)
        except Exception as e:  # noqa: BLE001 — a nudge, never a failure
            _log.debug("remote bridge check skipped: %s", e)
    t = threading.Timer(delay_seconds, _run)
    t.daemon = True
    t.start()


def bridge_owner(svc_is, *, sleep=None, wait_seconds: int = 20) -> str:
    """Who drives the remote on a Linux TV: "service" (the older separate
    sofabaton-u2-bridge service) or "player" (the bridge inside the player).

    The service only when it RUNS: one that was enabled but had failed or
    been stopped left the remote dead (review 2026-12-05). At boot it can
    start a moment after the player, so an enabled one gets a little time.
    svc_is(verb) answers `systemctl --user <verb>` for the service."""
    import time
    sleep = sleep or time.sleep
    if svc_is("is-active"):
        return "service"
    if svc_is("is-enabled"):
        for _ in range(wait_seconds):
            sleep(1)
            if svc_is("is-active"):
                return "service"
    return "player"
