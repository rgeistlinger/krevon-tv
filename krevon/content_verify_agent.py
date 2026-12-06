"""Background agent: episode content verification (krevon/
content_verify.py does the work). Trails the transcripts agent — a
season becomes checkable the moment its last file is transcribed.

CPU-only (sqlite + regex over transcript JSON, one TMDB call per
season), so unlike the break judge it never waits on the GPU.
Report-only: verdicts land in content_verify; nothing is remapped.

Tunables in main_config.json under `content_verify`:
    {"enabled": true, "batch_episodes": 500, "interval_seconds": 900,
     "startup_delay_seconds": 600, "overnight_only": false}
"overnight_only": true works only from 01:00 to 07:00 (krevon/overnight.py).
"""
from __future__ import annotations

import logging
from krevon import overnight
from krevon.agent_supervisor import supervised
import threading
from typing import Optional

_log = logging.getLogger("Krevon.content_verify_agent")

_DEFAULT_BATCH = 500
_DEFAULT_INTERVAL_SECONDS = 900
_DEFAULT_STARTUP_DELAY_SECONDS = 600


class _Singleton:
    instance: Optional["ContentVerifyAgent"] = None
    lock = threading.Lock()


def _load_config() -> dict:
    try:
        from krevon.station_io import StationIO
        mc = StationIO().load_main_config() or {}
        block = (mc.get("content_verify") or {}) if isinstance(mc, dict) \
            else {}
        return block if isinstance(block, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


class ContentVerifyAgent:

    def __init__(self):
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=supervised(self._run, "content_verify_agent", self), name="content-verify-agent", daemon=True)

    def start(self) -> None:
        if self._thread.is_alive():
            return
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        cfg = _load_config()
        delay = float(cfg.get("startup_delay_seconds",
                              _DEFAULT_STARTUP_DELAY_SECONDS))
        if delay > 0 and self._stop.wait(delay):
            return
        _log.info("content_verify_agent: started")
        while not self._stop.is_set():
            cfg = _load_config()
            interval = max(60.0, float(cfg.get(
                "interval_seconds", _DEFAULT_INTERVAL_SECONDS)))
            # "overnight_only": work only in the night window (the light
            # profile sets it on a small server; krevon/overnight.py).
            if cfg.get("enabled", True) and not overnight.is_open(cfg):
                if self._stop.wait(overnight.wait_seconds(cfg)):
                    return
                continue
            if cfg.get("enabled", True):
                try:
                    from krevon import content_verify as cv
                    tally = cv.run_batch(max(1, int(cfg.get(
                        "batch_episodes", _DEFAULT_BATCH))))
                    judged = sum(n for k, n in tally.items()
                                 if k not in ("skipped", "error"))
                    if judged or tally.get("error"):
                        _log.info("content_verify_agent: %s",
                                  dict(tally))
                    # Definite identifications get their titles written
                    # into the filenames (expected behaviour). Logged
                    # per rename for reversal; each rename is journaled
                    # (episode_rename.apply), so a failed database write
                    # puts the files back and a crash is settled at the
                    # next start.
                    if cfg.get("auto_rename", True):
                        from krevon.episode_rename import apply_ready
                        renamed = apply_ready()
                        if renamed:
                            _log.info("content_verify_agent: renamed %s",
                                      renamed)
                    # Golden rule (2026-09-29): numbers on disk
                    # must be the true episodes, so a fresh import is
                    # right. Seasons whose files are now all verified
                    # get renumbered; filename-locked shows never.
                    if cfg.get("auto_renumber", True):
                        from krevon.episode_renumber import auto_fix
                        fixed = auto_fix()
                        if fixed["renumbered"]:
                            _log.info("content_verify_agent: renumbered %s",
                                      fixed["renumbered"])
                    # Relabels and remaps change episode titles; the
                    # guide's upcoming blocks follow.
                    from krevon.block_titles import refresh_future_titles
                    refresh_future_titles()
                    # Catch-up for curated episodes whose .nfo is
                    # missing or stale (edits made before .nfo support,
                    # pins from backfill).
                    from krevon.episode_nfo import sync as _nfo_sync
                    nfo = _nfo_sync()
                    if nfo.get("written") or nfo.get("error"):
                        _log.info("content_verify_agent: nfo %s", nfo)
                except Exception as e:  # noqa: BLE001
                    _log.warning("content_verify_agent tick failed: %s",
                                 e)
            if self._stop.wait(interval):
                return
        _log.info("content_verify_agent: stopped")


def start_singleton() -> ContentVerifyAgent:
    with _Singleton.lock:
        if _Singleton.instance is None:
            _Singleton.instance = ContentVerifyAgent()
        _Singleton.instance.start()
        return _Singleton.instance
