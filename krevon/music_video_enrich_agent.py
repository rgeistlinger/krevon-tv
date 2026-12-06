"""Background agent that auto-enriches music-video metadata.

So the operator just drops new videos into a music-video station's folder
(e.g. Other/MTV) — the library scan adds the rows, and this agent fills in
the MTV-strap metadata (Song/Artist/Album/Director/Label/Year via IMVDb +
MusicBrainz) out-of-band, paced. Mirrors the Coming Up Next + subtitle
agents: singleton daemon thread, config-driven, idempotent, throttled.

Scope: only entries under a station whose `music_video_info` toggle is on
(folder = the station's playlist_dir / content_dir). New entries
(mv_is_music_video IS NULL) are processed first; classified music videos
still missing album/label are retried on a backoff, bounded by
mv_enrich_attempts, so the MusicBrainz-flaky fields fill in over time
without re-hitting the APIs forever.

Gating:
  * GLOBAL: main_config.json `music_video_enrich`
      {"enabled": true, "interval_seconds": 120, "per_tick_cap": 8,
       "max_attempts": 4, "backoff_hours": 12, "startup_delay_seconds": 45}
  * PER-STATION: the station's truthy `music_video_info` field.
"""
from __future__ import annotations

import logging
from krevon.agent_supervisor import supervised
import threading
from typing import List, Optional, Tuple

_log = logging.getLogger("Krevon.music_video_enrich_agent")

_DEFAULT_INTERVAL_SECONDS = 120
_DEFAULT_PER_TICK_CAP = 8
_DEFAULT_MAX_ATTEMPTS = 4
_DEFAULT_BACKOFF_HOURS = 12
_DEFAULT_STARTUP_DELAY_SECONDS = 45


class _Singleton:
    instance: Optional["MusicVideoEnrichAgent"] = None
    lock = threading.Lock()


class MusicVideoEnrichAgent:

    def __init__(self):
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=supervised(self._run, "music_video_enrich_agent", self), name="music-video-enrich-agent", daemon=True,
        )

    def start(self) -> None:
        if self._thread.is_alive():
            return
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    # ----- main loop -----

    def _run(self) -> None:
        cfg = _load_config()
        if not cfg.get("enabled", True):
            _log.info("music_video_enrich_agent: disabled via config")
            return
        delay = float(cfg.get("startup_delay_seconds",
                              _DEFAULT_STARTUP_DELAY_SECONDS))
        if delay > 0 and self._stop.wait(delay):
            return
        _log.info("music_video_enrich_agent: started")
        idle_logged = False
        while not self._stop.is_set():
            cfg = _load_config()
            if not cfg.get("enabled", True):
                if self._stop.wait(60):
                    return
                continue
            interval = max(30.0, float(cfg.get("interval_seconds",
                                               _DEFAULT_INTERVAL_SECONDS)))
            try:
                did = self._tick(cfg)
                if did == 0 and not idle_logged:
                    _log.info("music_video_enrich_agent: caught up")
                    idle_logged = True
                elif did > 0:
                    idle_logged = False
            except Exception as e:  # noqa: BLE001
                _log.warning("music_video_enrich_agent tick failed: %s", e)
            if self._stop.wait(interval):
                return
        _log.info("music_video_enrich_agent: stopped")

    def _tick(self, cfg: dict) -> int:
        cap = max(1, int(cfg.get("per_tick_cap", _DEFAULT_PER_TICK_CAP)))
        max_attempts = max(1, int(cfg.get("max_attempts", _DEFAULT_MAX_ATTEMPTS)))
        backoff_hours = max(0, int(cfg.get("backoff_hours", _DEFAULT_BACKOFF_HOURS)))

        from krevon import music_video_enricher as mve
        from krevon.library_io import LibraryIO
        io = LibraryIO()

        folders = _music_video_folders()
        if not folders:
            return 0

        # Gather candidates across all enabled stations, capped overall.
        candidates: List[str] = []
        for folder in folders:
            if len(candidates) >= cap:
                break
            rows = io.list_mv_enrich_candidates(
                folder, limit=cap - len(candidates),
                max_attempts=max_attempts, backoff_hours=backoff_hours,
            )
            candidates.extend(rows)
        if not candidates:
            return 0

        done = 0
        for rp in candidates:
            if self._stop.is_set():
                break
            try:
                info = mve.enrich_realpath(rp, io=io)
                done += 1
                if info and info.get("is_music_video"):
                    _log.info("music_video_enrich: %s → %s / %s",
                              info.get("mv_artist"), info.get("mv_title"),
                              info.get("mv_source"))
            except Exception as e:  # noqa: BLE001
                _log.warning("music_video_enrich failed for %s: %s", rp, e)
        return done


def _music_video_folders() -> List[str]:
    """Content folders of every station with the music_video_info toggle on
    (playlist_dir or content_dir). Dedup, drop blanks."""
    try:
        from krevon.station_manager import StationManager
        stations = StationManager().stations
    except Exception as e:  # noqa: BLE001
        _log.warning("music_video_enrich_agent: station list failed: %s", e)
        return []
    out: List[str] = []
    for st in stations:
        if not st.get("music_video_info"):
            continue
        folder = (st.get("playlist_dir") or st.get("content_dir") or "").strip()
        if folder and folder not in out:
            out.append(folder)
    return out


def _load_config() -> dict:
    try:
        from krevon.station_io import StationIO
        mc = StationIO().load_main_config() or {}
        block = (mc.get("music_video_enrich") or {}) if isinstance(mc, dict) else {}
        return block if isinstance(block, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def start_singleton() -> MusicVideoEnrichAgent:
    with _Singleton.lock:
        if _Singleton.instance is None:
            _Singleton.instance = MusicVideoEnrichAgent()
        _Singleton.instance.start()
        return _Singleton.instance
