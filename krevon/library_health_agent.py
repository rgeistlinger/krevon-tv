"""Background agent: the nightly library health pass
(krevon/library_health.py). Every check that kept the library clean on
2026-09-30 — rows vs disk, numbering, pins/.nfo, sequences, upcoming
blocks, duplicate dialogue, wrong subtitles — plus a decode check of
files new or changed since the last night. Results appear on Library
Admin → Health. Report-only.

Tunables in main_config.json under `library_health`:
    {"enabled": true, "hour": 4}
"""
from __future__ import annotations

import datetime
import logging
from krevon.agent_supervisor import supervised
import threading
from typing import Optional

_log = logging.getLogger("Krevon.library_health_agent")


class _Singleton:
    instance: Optional["LibraryHealthAgent"] = None
    lock = threading.Lock()


def _config() -> dict:
    try:
        from krevon.station_io import StationIO
        mc = StationIO().load_main_config() or {}
        block = mc.get("library_health") if isinstance(mc, dict) else None
        return block if isinstance(block, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _ran_today(hour: int) -> bool:
    """A pass already finished since today's run hour."""
    from krevon import library_health
    conn = library_health._conn()
    try:
        r = conn.execute("SELECT MAX(started_at) FROM library_health_runs"
                         ).fetchone()
    finally:
        conn.close()
    if not r or not r[0]:
        return False
    now = datetime.datetime.now()
    slot = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    if now < slot:
        slot -= datetime.timedelta(days=1)
    return datetime.datetime.fromtimestamp(r[0]) >= slot


class LibraryHealthAgent:

    def __init__(self):
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=supervised(self._run, "library_health_agent", self), name="library-health-agent", daemon=True)

    def start(self) -> None:
        if not self._thread.is_alive():
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        if self._stop.wait(300):
            return
        _log.info("library_health_agent: started")
        while not self._stop.is_set():
            cfg = _config()
            hour = int(cfg.get("hour", 4)) % 24
            # Only in the small hours (a 3-hour window from `hour`), so
            # a restart in the evening never starts a pass in prime time.
            in_window = (datetime.datetime.now().hour - hour) % 24 < 3
            if cfg.get("enabled", True) and in_window and \
                    not _ran_today(hour):
                try:
                    from krevon import library_health
                    res = library_health.run()
                    _log.info("library_health_agent: %s", res)
                    # Then fix what it found in subtitles: each one moves
                    # to the file whose dialogue it is, spares go to
                    # .Trash, bare files are fetched again.
                    from krevon import subtitle_repair
                    _log.info("library_health_agent: subtitles %s",
                              subtitle_repair.run())
                    # Then their timing: a subtitle shifted or timed for
                    # another frame rate is retimed to the speech; one
                    # that can't be is fetched again (subtitle_sync).
                    from krevon import subtitle_sync
                    sync = subtitle_sync.run(budget_seconds=2 * 3600)
                    sync["off-line"] = len(sync.get("off-line") or [])
                    _log.info("library_health_agent: subtitle timing %s",
                              sync)
                    # And keep the folders to media only (junk, torrent
                    # adverts, stale temp files, old retired commercials
                    # -> .Trash).
                    from krevon import folder_sweep
                    _log.info("library_health_agent: folders %s",
                              folder_sweep.run())
                    # Commercials cut wrong (several ads in one clip, a
                    # scrap of the next one, fragments) — new or changed
                    # files only; the Commercials page lists them.
                    from krevon import commercial_health
                    _log.info("library_health_agent: commercials %s",
                              commercial_health.scan(workers=1))
                    # And what each new one IS (brand — product) + ads cut
                    # hard together, from its transcript; yields the GPU
                    # like the break judge, finishes the next night.
                    from krevon import commercial_names
                    _log.info("library_health_agent: commercial names %s",
                              commercial_names.run())
                except Exception as e:  # noqa: BLE001
                    _log.warning("library_health_agent pass failed: %s", e)
            self._stop.wait(600)
        _log.info("library_health_agent: stopped")


def start_singleton() -> LibraryHealthAgent:
    with _Singleton.lock:
        if _Singleton.instance is None:
            _Singleton.instance = LibraryHealthAgent()
        _Singleton.instance.start()
        return _Singleton.instance
