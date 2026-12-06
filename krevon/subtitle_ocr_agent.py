"""Background daemon that OCRs image-based subtitle streams into
.srt sidecars so the existing subtitle pipeline picks them up.

Architecture mirrors `tmdb_image_cache_agent`:
  - Singleton daemon thread, master-only.
  - Polls every interval_seconds for category='movies' / 'shows'
    entries that have image-only subs (no text subs, no sidecar).
  - Per-tick cap so a freshly-scanned 5000-file library doesn't
    queue 5000 ffmpeg+tesseract jobs in one shot.
  - State tracked in `runtime/subtitle_ocr_state.json` keyed by
    realpath so we don't re-OCR finished files or hammer a
    permanently-broken one in a tight loop.

State values per realpath:
  - 'done'           : sidecar written; sidecar discovery picks it
                       up automatically.
  - 'no_image_subs'  : checked, nothing to do (no image subs, OR
                       text/sidecar already present).
  - 'unsupported'    : has image subs but format we don't OCR yet
                       (VOBSUB at v1). Won't retry until format
                       support lands.
  - 'failed'         : OCR attempted and failed; retry after
                       `_FAILURE_RETRY_HOURS` so we eventually
                       pick up tooling fixes / partial libraries.

Tunables live in main_config.json under `subtitle_ocr`:

    {
      "enabled": true,           // master switch
      "interval_seconds": 600,
      "per_tick_files_cap": 3,
      "languages": ["eng"],
      "startup_delay_seconds": 60
    }

2026-05-21, Phase D.2.
"""
from __future__ import annotations

import datetime
import json
import logging
from krevon.agent_supervisor import supervised
import os
import tempfile
import threading
from typing import Any, Dict, List, Optional, Tuple

_log = logging.getLogger("Krevon.subtitle_ocr_agent")


# Defaults — used when main_config has no subtitle_ocr block.
_DEFAULT_INTERVAL_SECONDS = 600           # 10 minutes
# One file per tick. A single PGS rip on a 2hr Blu-ray can run 5-15
# minutes with Tesseract; running multiple in a row starves the
# FastAPI event loop and the host's other services. Pacing 1 file
# every 10 min is plenty for a household library (5000+ files would
# still complete in ~35 days).
_DEFAULT_PER_TICK_FILES_CAP = 1
_DEFAULT_STARTUP_DELAY_SECONDS = 60
_DEFAULT_LANGUAGES: List[str] = ["eng"]

# How long to wait before retrying a file that previously failed.
# Keeps a permanently-broken file from re-OCRing every interval.
_FAILURE_RETRY_HOURS = 24

# Where the per-file state cache lives.
_STATE_PATH = "runtime/subtitle_ocr_state.json"

# Rows scanned per tick by the rotating cursor. classify() (one
# ffprobe) runs on un-stated candidates up to this many; actual OCR
# transcodes stay capped at per_tick_files_cap. Sweeps a 10k library
# in ~50 ticks.
_SCAN_WINDOW = 200


class _Singleton:
    instance: Optional["SubtitleOcrAgent"] = None
    lock = threading.Lock()


class SubtitleOcrAgent:

    def __init__(self):
        self._stop = threading.Event()
        self._state_lock = threading.Lock()
        self._thread = threading.Thread(
            target=supervised(self._run, "subtitle_ocr_agent", self),
            name="subtitle-ocr-agent",
            daemon=True,
        )

    # ----- public API -----

    def start(self) -> None:
        if self._thread.is_alive():
            return
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    # ----- state file -----

    def _load_state(self) -> Dict[str, Dict[str, Any]]:
        with self._state_lock:
            try:
                with open(_STATE_PATH, "r", encoding="utf-8") as fh:
                    raw = json.load(fh)
                    if isinstance(raw, dict):
                        return raw
            except FileNotFoundError:
                pass
            except Exception as e:  # noqa: BLE001
                _log.warning("state load failed (%s): %s", _STATE_PATH, e)
            return {}

    def _save_state(self, state: Dict[str, Dict[str, Any]]) -> None:
        with self._state_lock:
            try:
                os.makedirs(os.path.dirname(_STATE_PATH), exist_ok=True)
                # Atomic write via tempfile + os.replace so a crash
                # during write doesn't leave a half-written JSON.
                fd, tmp = tempfile.mkstemp(
                    prefix=".sub-ocr-state-", suffix=".json",
                    dir=os.path.dirname(_STATE_PATH) or ".",
                )
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                    json.dump(state, fh, indent=2, sort_keys=True)
                os.replace(tmp, _STATE_PATH)
            except Exception as e:  # noqa: BLE001
                _log.warning("state save failed (%s): %s", _STATE_PATH, e)

    def _record(self, state: Dict[str, Dict[str, Any]],
                realpath: str, *, status: str,
                error: Optional[str] = None) -> None:
        state[realpath] = {
            "status": status,
            "error": error,
            "attempted_at": datetime.datetime.utcnow().isoformat(timespec="seconds") + "Z",
        }

    # ----- main loop -----

    def _run(self) -> None:
        cfg = _load_config()
        # Off in the config: wait, do not end — the Features page can
        # switch it on (the light profile starts it off on a small
        # server), and that must work without a restart.
        if not cfg.get("enabled", True):
            _log.info("subtitle_ocr_agent: off via config; waiting to be "
                      "switched on")
        startup_delay = float(cfg.get("startup_delay_seconds",
                                       _DEFAULT_STARTUP_DELAY_SECONDS))
        if startup_delay > 0 and self._stop.wait(startup_delay):
            return
        paused = not cfg.get("enabled", True)
        if not paused:
            _log.info("subtitle_ocr_agent: started")
        while not self._stop.is_set():
            cfg = _load_config()
            if not cfg.get("enabled", True):
                if not paused:
                    _log.info("subtitle_ocr_agent: paused via config")
                    paused = True
                if self._stop.wait(60):
                    return
                continue
            if paused:
                _log.info("subtitle_ocr_agent: started")
                paused = False
            interval = max(60.0, float(cfg.get("interval_seconds",
                                               _DEFAULT_INTERVAL_SECONDS)))
            cap = max(1, int(cfg.get("per_tick_files_cap",
                                     _DEFAULT_PER_TICK_FILES_CAP)))
            langs = cfg.get("languages") or _DEFAULT_LANGUAGES
            if not isinstance(langs, list) or not langs:
                langs = _DEFAULT_LANGUAGES
            try:
                self._tick(cap=cap, languages=list(langs))
            except Exception as e:  # noqa: BLE001
                _log.warning("subtitle_ocr_agent tick failed: %s", e)
            if self._stop.wait(interval):
                return
        _log.info("subtitle_ocr_agent: stopped")

    def _tick(self, *, cap: int, languages: List[str]) -> None:
        from krevon import subtitle_ocr
        # Without its tools every picture-subtitle file failed with a
        # WARNING, file after file (the Mac and Windows server apps):
        # idle instead, and say why once.
        why = subtitle_ocr.unavailable_reason()
        if why:
            if why != getattr(self, "_idle_said", None):
                _log.info("subtitle_ocr_agent: idle — %s", why)
                self._idle_said = why
            return
        self._idle_said = None
        state = self._load_state()
        # Rotating cursor over the whole library — same fix as the
        # fetch agent. Each tick scans WINDOW rows from the cursor
        # then advances (wrap at end), so we never get stuck on the
        # alphabetically-first window. classify() (one ffprobe) runs
        # on un-stated candidates up to WINDOW; actual OCR transcodes
        # stay capped at `cap`.
        cursor = int(state.get("__cursor__", 0) or 0)
        candidates, total = self._select_candidates(offset=cursor,
                                                    window=_SCAN_WINDOW)
        now = datetime.datetime.utcnow()
        # If OpenSubtitles is configured, the fetch agent runs FIRST
        # in product priority — text subs from OpenSubtitles beat
        # OCR'd-from-bitmap quality. OCR only runs as a fallback
        # when fetch has tried and got no match. When fetch is
        # unconfigured, OCR proceeds immediately (no fetch to wait
        # for). Load the fetch agent's state file once per tick so
        # we don't re-read it per file.
        fetch_configured = self._fetch_is_configured()
        fetch_state = self._load_fetch_state() if fetch_configured else {}
        processed = 0
        for realpath in candidates:
            if self._stop.is_set() or processed >= cap:
                break
            if not realpath or not os.path.isfile(realpath):
                continue
            row = state.get(realpath) or {}
            status = row.get("status")
            if status in ("done", "no_image_subs", "unsupported"):
                continue
            if status == "failed":
                try:
                    last = datetime.datetime.fromisoformat(
                        (row.get("attempted_at") or "").rstrip("Z"),
                    )
                except ValueError:
                    last = None
                if last and (now - last).total_seconds() < _FAILURE_RETRY_HOURS * 3600:
                    continue

            # Defer to the fetch agent when OpenSubtitles is configured.
            # Skip this file if fetch hasn't recorded a verdict yet OR
            # if fetch succeeded (sidecar already on disk). Only run
            # OCR when fetch tried and got 'no_match' / 'failed'.
            if fetch_configured:
                f_row = fetch_state.get(realpath) or {}
                f_status = f_row.get("status")
                if f_status is None:
                    # Fetch hasn't tried this file yet — wait for it.
                    continue
                if f_status == "done":
                    # Fetch landed a sidecar; close OCR out for this
                    # file so we don't keep re-evaluating.
                    self._record(state, realpath, status="no_image_subs",
                                 error="fetch already covered")
                    self._save_state(state)
                    continue
                # f_status in {'no_match', 'failed'} → fall through to OCR.

            bucket = subtitle_ocr.classify(realpath)
            if bucket == "no_image_subs":
                self._record(state, realpath, status="no_image_subs")
                self._save_state(state)
                continue
            if bucket == "vobsub":
                self._record(state, realpath, status="unsupported",
                             error="VOBSUB OCR not implemented in v1")
                self._save_state(state)
                continue
            # bucket == 'pgs'
            processed += 1
            _log.info("OCR'ing PGS subs for %s …", realpath)
            ok, err = subtitle_ocr.ocr_pgs_to_sidecar(realpath,
                                                     languages=languages)
            if ok:
                self._record(state, realpath, status="done")
            else:
                self._record(state, realpath, status="failed", error=err)
                _log.warning("OCR failed for %s: %s", realpath, err)
            self._save_state(state)

        # Advance the cursor past this window (wrap at end) so the next
        # tick scans fresh rows regardless of how much work happened.
        if total > 0:
            next_cursor = cursor + _SCAN_WINDOW
            if next_cursor >= total:
                next_cursor = 0
            state["__cursor__"] = next_cursor
            self._save_state(state)

    # ----- coordination with the fetch agent -----

    def _fetch_is_configured(self) -> bool:
        """True when OpenSubtitles credentials + master enable are
        all set. Mirrors the gate inside subtitle_fetch_agent so the
        two agents agree on which one drives. Cheap; called once
        per tick."""
        try:
            from krevon.server.api.features import load_subtitles_config
            cfg = load_subtitles_config()
            return bool(
                cfg.get("enabled")
                and cfg.get("opensubtitles_api_key")
                and cfg.get("opensubtitles_username")
                and cfg.get("opensubtitles_password")
            )
        except Exception:
            return False

    def _load_fetch_state(self) -> Dict[str, Dict[str, Any]]:
        """Read the fetch agent's state cache so OCR can defer to it.
        Lives at runtime/subtitle_fetch_state.json — see
        subtitle_fetch_agent for the schema."""
        try:
            with open("runtime/subtitle_fetch_state.json", "r",
                      encoding="utf-8") as fh:
                raw = json.load(fh)
                if isinstance(raw, dict):
                    return raw
        except FileNotFoundError:
            pass
        except Exception as e:  # noqa: BLE001
            _log.debug("fetch state read failed: %s", e)
        return {}

    # ----- candidate selection -----

    def _select_candidates(self, *, offset: int, window: int):
        """Return (realpaths, total_count) for a rotating window over
        the library. Ordered by stable `id` so the cursor visits every
        row once per sweep; new files (higher id) land at the tail."""
        from krevon import db_util
        from krevon.library_io import LibraryIO
        io = LibraryIO()
        with db_util.connect_db(io.db_path) as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT COUNT(*) FROM library_entries "
                " WHERE realpath IS NOT NULL "
                "   AND category IN ('movies', 'shows')"
            )
            total = int(cur.fetchone()[0])
            cur.execute(
                "SELECT realpath FROM library_entries "
                " WHERE realpath IS NOT NULL "
                "   AND category IN ('movies', 'shows') "
                " ORDER BY id "
                " LIMIT ? OFFSET ?",
                (int(window), int(offset)),
            )
            rows = cur.fetchall()
            cur.close()
        return [r[0] for r in rows if r and r[0]], total


# ----------------------------------------------------------------------
# Config + entry point
# ----------------------------------------------------------------------


def _load_config() -> dict:
    try:
        from krevon.station_io import StationIO
        mc = StationIO().load_main_config() or {}
        block = (mc.get("subtitle_ocr") or {}) if isinstance(mc, dict) else {}
        return block if isinstance(block, dict) else {}
    except Exception:
        return {}


def start_singleton() -> SubtitleOcrAgent:
    """Match the pattern used by airtime_credit_agent + the other
    long-running daemons. Idempotent."""
    with _Singleton.lock:
        if _Singleton.instance is None:
            _Singleton.instance = SubtitleOcrAgent()
        _Singleton.instance.start()
        return _Singleton.instance
