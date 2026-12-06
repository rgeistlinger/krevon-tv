"""The server stops with the server app that started it, and finishes its
own clean-up when asked to stop.

The Mac and Windows server apps start the server and pass their own
process id in KREVON_SUPERVISOR_PID. When the app went away without
stopping it, the server kept running on its own (2026-12-02, the Intel
test server: WindowServer crashed, macOS ended the session and quit the
app but not the server). The app, started again, found the port taken
every minute; its Restart and Quit no longer reached the server; and
nothing kept the Mac awake for it, so it idle-slept. `SupervisorWatch`
notices the app is gone and the server stops itself.

`exit_on_sigterm`: uvicorn raises the SIGTERM it shut down on again once
it has stopped, and with Python's default handler that ended the process
on the spot, before the server's `finally` that stops its helper
processes. A transcription batch outlived every stop of the Mac server
(same day). As SystemExit it unwinds through that `finally` instead.
"""
from __future__ import annotations

import os
import signal
import sys
import time
from typing import Callable, Optional

ENV = "KREVON_SUPERVISOR_PID"
#: Exit status for a stop by SIGTERM (128 + 15), as the shell reports it.
SIGTERM_EXIT = 143


def supervisor_pid(environ=None) -> Optional[int]:
    """The server app's process id, when an app started this server."""
    raw = (environ if environ is not None else os.environ).get(ENV, "")
    try:
        pid = int(str(raw).strip() or 0)
    except ValueError:
        return None
    return pid if pid > 0 else None


def _windows_alive(pid: int) -> bool:
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    synchronize = 0x00100000
    handle = kernel32.OpenProcess(synchronize, False, pid)
    if not handle:
        return ctypes.get_last_error() == 5      # access denied: it exists
    try:
        return kernel32.WaitForSingleObject(handle, 0) == 0x102   # WAIT_TIMEOUT
    finally:
        kernel32.CloseHandle(handle)


def _posix_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


class SupervisorWatch:
    """Whether the server app that started this server is still there.

    Started straight by the app (the usual case on a Mac), the server's
    parent changes the moment the app is gone: exact, and a process that
    later gets the app's old id can't fool it. Otherwise (Windows, or a
    wrapper in between) it asks whether that process still runs. Never
    os.kill on Windows: there it ends the process."""

    def __init__(self, pid: int,
                 getppid: Callable[[], int] = os.getppid,
                 alive: Optional[Callable[[int], bool]] = None,
                 windows: bool = os.name == "nt"):
        self.pid = pid
        self._getppid = getppid
        self._windows = windows
        self._direct = (not windows) and getppid() == pid
        self._alive = alive or (_windows_alive if windows else _posix_alive)

    def gone(self) -> bool:
        if self._direct:
            return self._getppid() != self.pid
        return not self._alive(self.pid)


def watch_for_stop(server, stop_file: Optional[str], watch: Optional[SupervisorWatch],
                   log, interval: float = 0.5,
                   sleep: Callable[[float], None] = time.sleep) -> None:
    """Until the server stops: a stop file the Windows app creates, or the
    server app gone, sets server.should_exit (uvicorn then stops cleanly)."""
    while not server.should_exit:
        if stop_file and os.path.exists(stop_file):
            log.info("stopping: the server app asked")
            server.should_exit = True
            return
        if watch is not None and watch.gone():
            log.info("stopping: the Krevon Server app that started this server "
                     "(process %d) is gone", watch.pid)
            server.should_exit = True
            return
        sleep(interval)


def exit_on_sigterm() -> None:
    """SIGTERM ends the server as SystemExit, so `finally` blocks run (see
    the module notes). Main thread only, as every signal handler."""
    def _handler(signum, frame):  # noqa: ARG001
        sys.exit(SIGTERM_EXIT)
    signal.signal(signal.SIGTERM, _handler)
