"""Background agent: intro/credits segment detection, one season per
tick (media_segments.py does the work). Same shape as the genre
backfill agent — periodic, idempotent, paced, no state file: the
media_segments_scan ledger in the library DB is the state, so newly
scanned-in episodes get picked up automatically.

Tunables in main_config.json under `media_segments`:
    {"enabled": true, "interval_seconds": 90,
     "startup_delay_seconds": 120, "overnight_only": false}
"overnight_only": true works only from 01:00 to 07:00 (krevon/overnight.py).

Phase 1 of backlog/media_segments_and_local_ai.md.
"""
from __future__ import annotations

import logging
from krevon import overnight
from krevon.agent_supervisor import supervised
import threading
from typing import Optional

_log = logging.getLogger("Krevon.media_segments_agent")

_DEFAULT_INTERVAL_SECONDS = 90
_DEFAULT_STARTUP_DELAY_SECONDS = 120


class _Singleton:
    instance: Optional["MediaSegmentsAgent"] = None
    lock = threading.Lock()


def _load_config() -> dict:
    try:
        from krevon.station_io import StationIO
        mc = StationIO().load_main_config() or {}
        block = (mc.get("media_segments") or {}) if isinstance(mc, dict) else {}
        return block if isinstance(block, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


class MediaSegmentsAgent:

    def __init__(self):
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=supervised(self._run, "media_segments_agent", self), name="media-segments-agent", daemon=True)

    def start(self) -> None:
        if self._thread.is_alive():
            return
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        cfg = _load_config()
        if not cfg.get("enabled", True):
            _log.info("media_segments_agent: disabled via config")
            return
        delay = float(cfg.get("startup_delay_seconds",
                              _DEFAULT_STARTUP_DELAY_SECONDS))
        if delay > 0 and self._stop.wait(delay):
            return
        _log.info("media_segments_agent: started")
        idle_logged = False
        while not self._stop.is_set():
            cfg = _load_config()
            if not cfg.get("enabled", True):
                if self._stop.wait(60):
                    return
                continue
            # "overnight_only": work only in the night window (the light
            # profile sets it on a small server; krevon/overnight.py).
            if not overnight.is_open(cfg):
                if self._stop.wait(overnight.wait_seconds(cfg)):
                    return
                continue
            interval = max(30.0, float(cfg.get(
                "interval_seconds", _DEFAULT_INTERVAL_SECONDS)))
            try:
                from krevon.media_segments import (
                    next_recap_pending_group, next_text_recap_group,
                    next_unscanned_group, scan_group, scan_group_recaps,
                    scan_group_text_recaps)
                group = next_unscanned_group()
                if group is not None:
                    idle_logged = False
                    scan_group(group[0], group[1])
                elif (rgroup := next_recap_pending_group()) is not None:
                    # Recap backfill: seasons scanned before the recap
                    # pass existed (2026-09-28) get it retrofitted.
                    idle_logged = False
                    scan_group_recaps(rgroup[0], rgroup[1])
                elif (tgroup := next_text_recap_group()) is not None:
                    # Words pass — cheap (no audio), so several
                    # seasons a tick: re-mixed recaps the audio pass
                    # missed, and episodes whose transcript came later.
                    idle_logged = False
                    for _ in range(10):
                        scan_group_text_recaps(tgroup[0], tgroup[1])
                        tgroup = next_text_recap_group()
                        if tgroup is None or self._stop.is_set():
                            break
                elif (ocr := _ocr_credits_batch()) is not None:
                    idle_logged = False
                else:
                    if not idle_logged:
                        _log.info("media_segments_agent: caught up — "
                                  "every season scanned")
                        idle_logged = True
            except Exception as e:  # noqa: BLE001
                _log.warning("media_segments_agent tick failed: %s", e)
            if self._stop.wait(interval):
                return
        _log.info("media_segments_agent: stopped")


# Credits read off the screen for episodes whose credits the audio
# match can't hear (krevon/credits_ocr.py). ~15 s of ffmpeg+tesseract
# each, so a few per tick.
_OCR_PER_TICK = 4


def _ocr_credits_batch():
    """OCR a few credits-less episodes; None when there are none."""
    from krevon import credits_ocr
    todo = credits_ocr.pending(_OCR_PER_TICK)
    if not todo:
        return None
    found = sum(1 for p, d in todo if credits_ocr.scan_one(p, d) is not None)
    _log.info("media_segments_agent: credits read on screen for %d of %d "
              "episode(s)", found, len(todo))
    return found


def start_singleton() -> MediaSegmentsAgent:
    with _Singleton.lock:
        if _Singleton.instance is None:
            _Singleton.instance = MediaSegmentsAgent()
        _Singleton.instance.start()
        return _Singleton.instance
