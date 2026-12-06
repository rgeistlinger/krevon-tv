"""Says what holds the database when it stays locked.

On 2026-11-30 the Windows server's database stayed locked for 17 hours
after its first full library scan: every agent and housekeeping task
failed with "database is locked" until the server was stopped, and the
log could not tell which part of the server held it. SQLite does not
say who holds a lock, so this asks the database every 15 seconds for a
moment of write access; when it has been refused for LOCKED_FOR seconds
it logs, once per episode, every thread of the server with where it is
in the code, and the server's helper processes. The next time, the log
names the holder.
"""
from __future__ import annotations

import logging
import sqlite3
import sys
import threading
import time
import traceback
from typing import Optional

_log = logging.getLogger("Krevon.db_lock_watch")

EVERY = 15          # seconds between checks
# Seconds refused before the server says where it is. Every part of the
# server waits 30 s for a lock and then fails, so a lock held for 90 s
# is already making things fail (2026-12-01: the Windows server's locks
# came and went, each long enough to fail an agent's tick).
LOCKED_FOR = 90

_started = False


def _can_write(db_path: str) -> bool:
    """A moment of write access: BEGIN IMMEDIATE takes the write lock,
    ROLLBACK gives it straight back. Nothing is written."""
    try:
        conn = sqlite3.connect(db_path, timeout=5, isolation_level=None)
    except sqlite3.Error:
        return True          # no database to watch (yet)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("ROLLBACK")
        return True
    except sqlite3.OperationalError as e:
        return "locked" not in str(e) and "busy" not in str(e)
    finally:
        conn.close()


def where_everyone_is() -> str:
    """Every thread's stack, and the helper processes, as text."""
    names = {t.ident: t.name for t in threading.enumerate()}
    out = []
    for ident, frame in sys._current_frames().items():
        if ident == threading.get_ident():
            continue
        out.append(f"--- thread {names.get(ident, ident)}")
        out.append("".join(traceback.format_stack(frame, limit=25)).rstrip())
    try:
        import psutil
        kids = psutil.Process().children(recursive=True)
        if kids:
            out.append("--- helper processes")
            for k in kids:
                try:
                    out.append(f"{k.pid} {' '.join(k.cmdline())[:300]}")
                except psutil.Error:
                    pass
    except Exception:  # noqa: BLE001
        pass
    return "\n".join(out)


def _watch(db_path: str) -> None:
    refused_since: Optional[float] = None
    told = False
    while True:
        time.sleep(EVERY)
        try:
            ok = _can_write(db_path)
        except Exception:  # noqa: BLE001
            continue
        now = time.monotonic()
        if ok:
            if told:
                _log.info("the database is writable again after %.0f minutes",
                          (now - refused_since) / 60)
            refused_since, told = None, False
            continue
        if refused_since is None:
            refused_since = now
        if not told and now - refused_since >= LOCKED_FOR:
            told = True
            _log.warning(
                "the database has been locked for %.0f minutes; where the "
                "server is:\n%s", (now - refused_since) / 60,
                where_everyone_is())


def start(db_path: Optional[str] = None) -> None:
    """Start the watch once per process (a daemon thread)."""
    global _started
    if _started:
        return
    if db_path is None:
        from krevon.library_io import LibraryIO
        db_path = LibraryIO().db_path
    _started = True
    threading.Thread(target=_watch, args=(db_path,), name="Krevon-db-lock-watch",
                     daemon=True).start()
