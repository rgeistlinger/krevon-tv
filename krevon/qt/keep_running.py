"""Keep the Windows player running, like a TV (2026-12-03).

Requirement: Krevon should never close itself without the user (other
than briefly during an update the user approved, and even then it should
reopen). A TV that closes itself isn't behaving like a TV.

A Linux TV has systemd to start it again. On Windows the installer sets up
a task, "Krevon Player Keep Running", that starts ``KrevonPlayer.exe
--keep-running`` when someone signs in and then once a minute. That start
looks first (``should_start``) and leaves at once, before Qt and before
the log, unless the player is wanted and not running.

"Wanted" is a marker file. A player that starts sets it (``wanted_on``);
only the person closing the player clears it (``wanted_off``): the Quit
button, or Alt+F4 / Close window, which Windows sends as SC_CLOSE (a
close the system or Task Scheduler asks for is a plain WM_CLOSE and
leaves the marker). So anything else that closes it, a crash or a PC that
shut down while it was on, brings it back within a minute or at the next
sign-in.
"""
from __future__ import annotations

import logging
import os
import sys

_log = logging.getLogger("Krevon.keep_running")

ARG = "--keep-running"
MUTEX_NAME = "krevon-player-qt.lock"     # the single-instance lock's name
WM_SYSCOMMAND = 0x0112
SC_CLOSE = 0xF060


def marker_path() -> str:
    from krevon.qt.platform_compat import app_temp_dir
    return os.path.join(app_temp_dir(), "keep-running")


def wanted() -> bool:
    return os.path.exists(marker_path())


def wanted_on() -> None:
    try:
        with open(marker_path(), "w", encoding="utf-8") as f:
            f.write("the player is on; it is started again if anything but its user closes it\n")
    except OSError as e:
        _log.info("keep-running marker not written: %s", e)


def wanted_off(reason: str) -> None:
    try:
        os.remove(marker_path())
        _log.info("closed by the user (%s): it stays closed", reason)
    except FileNotFoundError:
        pass
    except OSError as e:
        _log.info("keep-running marker not removed: %s", e)


def player_running() -> bool:
    """Is another player holding the single-instance lock? Looks, does
    not take it."""
    if sys.platform != "win32":
        return False
    import ctypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenMutexW.restype = ctypes.c_void_p
    k32.OpenMutexW.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p]
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    SYNCHRONIZE = 0x00100000
    handle = k32.OpenMutexW(SYNCHRONIZE, 0, MUTEX_NAME)
    if handle:
        k32.CloseHandle(handle)
        return True
    return False


def should_start() -> bool:
    """For a ``--keep-running`` start: start the player only if it is
    wanted and not already running."""
    return wanted() and not player_running()


def is_user_close(message: int, wparam: int) -> bool:
    return message == WM_SYSCOMMAND and (wparam & 0xFFF0) == SC_CLOSE


def install_close_watch(app) -> object:
    """Notice the user closing the window (Alt+F4, Close window): Windows
    sends SC_CLOSE for those, a plain WM_CLOSE when the system or Task
    Scheduler closes it. Returns the filter; keep a reference."""
    from PySide6.QtCore import QAbstractNativeEventFilter

    class _CloseWatch(QAbstractNativeEventFilter):
        def nativeEventFilter(self, event_type, message):
            try:
                if bytes(event_type) == b"windows_generic_MSG":
                    import ctypes.wintypes
                    msg = ctypes.wintypes.MSG.from_address(int(message))
                    if is_user_close(msg.message, msg.wParam):
                        wanted_off("Alt+F4 or Close window")
            except Exception:  # noqa: BLE001 — never in the way of the window
                pass
            return False, 0

    watch = _CloseWatch()
    app.installNativeEventFilter(watch)
    return watch
