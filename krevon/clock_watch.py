"""Start the Mac or Windows server app again when the computer's time zone
changes (2026-12-03).

A process reads its time zone once, when it starts: change the zone in
System Settings or Windows Settings while Krevon Server runs, and it keeps
building schedules, airing blocks and drawing the Guide in the old zone
until it is restarted, with nothing to say so. That happened setting up an
iMac that macOS had placed in Pacific time. Once a minute this compares the
computer's zone with the one the server started in; when it differs, it
waits until the server is not in the middle of something (a schedule
build, a transcode, an import, a scan), says so in the log and exits with
the restart code, and the app starts the server again in the new zone.

Docker is left alone: there the zone is the container's TZ, which a change
on the host does not touch.
"""
import logging
import os
import threading
import time
from typing import Callable, Optional

from krevon import clock_zone, install_kind

_log = logging.getLogger("Krevon.clock_watch")

CHECK_EVERY_S = 60.0
_started = False


def current_zone() -> str:
    """The computer's zone now, not the one cached at start: tzlocal keeps
    its first answer on Windows unless told to look again."""
    if os.name == "nt":
        try:
            import tzlocal
            tzlocal.reload_localzone()
        except Exception:  # noqa: BLE001 — not installed, or no answer
            pass
    return clock_zone.local_zone_name()


def watches_here() -> bool:
    """Only the server apps, and only when no TZ fixes the zone."""
    return install_kind.is_server_app() and not (os.environ.get("TZ") or "").strip()


def _busy() -> bool:
    try:
        from krevon.tmdb_refresh import _master_is_busy
        return bool(_master_is_busy())
    except Exception:  # noqa: BLE001
        return False


def check(started_zone: str, zone: Callable[[], str] = current_zone,
          busy: Callable[[], bool] = _busy,
          restart: Optional[Callable[[], None]] = None) -> str:
    """One look: "same", "waiting" (changed, but the server is busy) or
    "restarting"."""
    now = zone()
    if not now or now == started_zone:
        return "same"
    if busy():
        _log.info("time zone changed from %s to %s; restarting once the "
                  "current work is done", started_zone, now)
        return "waiting"
    _log.info("time zone changed from %s to %s: restarting so schedules "
              "and the Guide use it; %s", started_zone, now,
              install_kind.restarted_by())
    if restart is None:
        from krevon import process_exit
        restart = lambda: process_exit.exit_now(install_kind.restart_exit_code())  # noqa: E731
    restart()
    return "restarting"


def start_singleton() -> None:
    global _started
    if _started or not watches_here():
        return
    _started = True
    started_zone = current_zone()

    def _loop():
        while True:
            time.sleep(CHECK_EVERY_S)
            try:
                if check(started_zone) == "restarting":
                    return
            except Exception as e:  # noqa: BLE001 — never take the server down
                _log.info("time zone check failed: %s", e)

    threading.Thread(target=_loop, name="clock-watch", daemon=True).start()
    _log.info("watching for a time zone change (now %s)", started_zone)
