"""Launch at login for the Windows player (2026-12-03: a start-on-boot
toggle like the Mac player's). The on-TV Settings, This Player, Launch
at login: the per-user Run
entry Windows reads at sign-in, the same place the Krevon Server app
keeps its own. Only for the installed player (a frozen KrevonPlayer.exe);
from source there is nothing sensible to point Windows at.
"""
from __future__ import annotations

import logging
import sys

_log = logging.getLogger("Krevon.windows_autostart")

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE = "Krevon Player"


def available() -> bool:
    return sys.platform == "win32" and bool(getattr(sys, "frozen", False))


def _command() -> str:
    return f'"{sys.executable}"'


def enabled() -> bool:
    if not available():
        return False
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            value, _ = winreg.QueryValueEx(k, VALUE)
            return bool(str(value).strip())
    except OSError:
        return False


def set_enabled(on: bool) -> bool:
    """Turn it on or off; returns what it is now."""
    if not available():
        return False
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
            if on:
                winreg.SetValueEx(k, VALUE, 0, winreg.REG_SZ, _command())
            else:
                try:
                    winreg.DeleteValue(k, VALUE)
                except FileNotFoundError:
                    pass
        _log.info("launch at login %s", "on" if on else "off")
    except OSError as e:
        _log.info("launch at login not changed: %s", e)
    return enabled()
