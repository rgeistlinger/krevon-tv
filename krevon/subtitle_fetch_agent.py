"""Background daemon that fetches subtitles from OpenSubtitles for
every library entry that doesn't have any.

The intended end state: every video has subs available the moment
the user opens it, without ever clicking 'fetch'. Three tiers compose
to make that happen:

  1. Discovery   (web_hls): sidecar/text-embedded → player picker
  2. OCR         (subtitle_ocr_agent): PGS → sidecar
  3. ONLINE      (this agent): OpenSubtitles → sidecar

This agent runs FIRST in product priority (human-translated subs beat
OCR'd-from-bitmaps quality), but architecturally the two backfill
agents are independent — they both target 'no sidecar exists yet' and
neither overwrites. If both produce a result for the same file we
keep both sidecars; the player picker shows multiple language
options.

Gating
------
The agent is a no-op unless OpenSubtitles is fully configured:
  - subtitles.enabled == True (Features page master switch)
  - api_key, username, password all set

Without credentials it idles and logs once per startup. The product
expectation is that the first-run wizard prompts for credentials, or
documents the gap. A truly zero-config tier requires a Krevon-managed
shared account, which is product-level decision out of scope here.

State + pacing
--------------
- Per-realpath state in runtime/subtitle_fetch_state.json
  values: 'done' | 'no_match' | 'unconfigured' | 'failed'
- Per-tick cap (default 5 files) — OpenSubtitles has daily quotas
  (10 downloads/day free, 100s on paid), so we move slowly.
- 24h backoff on 'no_match' / 'failed' so we eventually retry as
  OpenSubtitles' catalog improves and as files get re-released.
- 60s pause + early-exit when OpenSubtitlesError surfaces (quota /
  rate limit / auth) — we'll pick up again next tick.

Phase D.2.2 of in-browser playback. 2026-05-21.
"""
from __future__ import annotations

import datetime
import json
import logging
from krevon.agent_supervisor import supervised
import os
import tempfile
import threading
from typing import Any, Dict, List, Optional

_log = logging.getLogger("Krevon.subtitle_fetch_agent")


_DEFAULT_INTERVAL_SECONDS = 600
_DEFAULT_PER_TICK_FILES_CAP = 5
_DEFAULT_STARTUP_DELAY_SECONDS = 45
_FAILURE_RETRY_HOURS = 24
_STATE_PATH = "runtime/subtitle_fetch_state.json"
# Files other parts of Krevon want fetched again (subtitle_repair leaves
# a file without a subtitle; transcript subtitles due a fresh look). The
# agent holds its state in memory during a tick, so others never edit
# the state file — they append here and the agent applies it.
_RETRY_PATH = "runtime/subtitle_fetch_retry.json"
_RETRY_LOCK = threading.Lock()


def _awaiting_transcript(realpath: str) -> bool:
    """True while transcription is on and this file hasn't been through
    it yet (a file Whisper gave up on doesn't wait for ever)."""
    try:
        from krevon.station_io import StationIO
        mc = StationIO().load_main_config() or {}
        tr = mc.get("transcripts") if isinstance(mc, dict) else None
        if isinstance(tr, dict) and tr.get("enabled") is False:
            return False
        import importlib.util
        if importlib.util.find_spec("faster_whisper") is None:
            return False
        from krevon.content_verify import _conn
        conn = _conn()
        try:
            r = conn.execute("SELECT status FROM transcripts_index "
                             "WHERE path = ?", (realpath,)).fetchone()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 — can't tell: don't hold the file
        return False
    return not r or r[0] not in ("ok", "failed")


def request_retry(realpaths) -> None:
    """Ask the agent to forget these files' attempts (it fetches them
    again from OpenSubtitles, then falls back to the transcript)."""
    realpaths = [p for p in realpaths if p]
    if not realpaths:
        return
    with _RETRY_LOCK:
        try:
            with open(_RETRY_PATH) as fh:
                cur = set(json.load(fh))
        except (OSError, ValueError):
            cur = set()
        cur.update(realpaths)
        tmp = _RETRY_PATH + ".tmp"
        with open(tmp, "w", newline="\n") as fh:
            json.dump(sorted(cur), fh)
        os.chmod(tmp, 0o644)
        os.replace(tmp, _RETRY_PATH)


def _take_retries() -> List[str]:
    with _RETRY_LOCK:
        try:
            with open(_RETRY_PATH) as fh:
                cur = json.load(fh)
        except (OSError, ValueError):
            return []
        try:
            os.remove(_RETRY_PATH)
        except OSError:
            pass
        return list(cur or [])
# Rows scanned per tick by the rotating cursor. Bounds per-tick
# ffprobe cost (has_player_pickable_subtitle runs on each un-stated
# candidate) while still sweeping a 10k-entry library in ~50 ticks.
_SCAN_WINDOW = 200



# fetch_for outcomes that mean "OpenSubtitles answered: nothing usable".
class _RecheckSkipped(Exception):
    pass


_NOTHING_USABLE = ("not_found", "wrong_episode", "no_link", "empty",
                   "unverified", "out_of_step")

class _Singleton:
    instance: Optional["SubtitleFetchAgent"] = None
    lock = threading.Lock()


class SubtitleFetchAgent:

    def __init__(self):
        self._stop = threading.Event()
        self._state_lock = threading.Lock()
        self._thread = threading.Thread(
            target=supervised(self._run, "subtitle_fetch_agent", self),
            name="subtitle-fetch-agent",
            daemon=True,
        )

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
                fd, tmp = tempfile.mkstemp(
                    prefix=".sub-fetch-state-", suffix=".json",
                    dir=os.path.dirname(_STATE_PATH) or ".",
                )
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                    json.dump(state, fh, indent=2, sort_keys=True)
                os.replace(tmp, _STATE_PATH)
            except Exception as e:  # noqa: BLE001
                _log.warning("state save failed (%s): %s", _STATE_PATH, e)

    def _record(self, state, realpath, *, status, detail=None):
        state[realpath] = {
            "status": status,
            "detail": detail,
            "attempted_at": datetime.datetime.utcnow().isoformat(timespec="seconds") + "Z",
        }

    # ----- main loop -----

    def _run(self) -> None:
        startup_delay = _DEFAULT_STARTUP_DELAY_SECONDS
        if self._stop.wait(startup_delay):
            return
        _log.info("subtitle_fetch_agent: started")
        warned_unconfigured = False
        while not self._stop.is_set():
            try:
                changed, was_configured = self._tick()
                if not was_configured and not warned_unconfigured:
                    _log.info(
                        "subtitle_fetch_agent: idle — OpenSubtitles not "
                        "configured (Features page → Subtitles). Add a "
                        "free OpenSubtitles account to enable auto-fetch.",
                    )
                    warned_unconfigured = True
                elif was_configured:
                    warned_unconfigured = False
            except Exception as e:  # noqa: BLE001
                _log.warning("subtitle_fetch_agent tick failed: %s", e)
            if self._stop.wait(_DEFAULT_INTERVAL_SECONDS):
                return
        _log.info("subtitle_fetch_agent: stopped")

    def _tick(self):
        """One pass. Returns (changed_count, was_configured)."""
        from krevon.server.api.features import load_subtitles_config
        cfg = load_subtitles_config()
        if not (cfg.get("enabled")
                and cfg.get("opensubtitles_api_key")
                and cfg.get("opensubtitles_username")
                and cfg.get("opensubtitles_password")):
            return 0, False

        from krevon import subtitle_fetch as _sf
        # A configuration OpenSubtitles refuses can't be fixed by
        # retrying: say so once (the Features page shows it too) and
        # idle until the settings change.
        problem = _sf.config_problem(cfg["opensubtitles_api_key"],
                                     cfg["opensubtitles_username"],
                                     cfg["opensubtitles_password"])
        if problem:
            # Warn once per kind of refusal; the retry time in the
            # message changes every cycle.
            kind = problem.split(";")[0]
            if kind != getattr(self, "_config_warned", None):
                _log.warning("subtitle_fetch_agent: paused — %s", problem)
                self._config_warned = kind
            else:
                _log.info("subtitle_fetch_agent: paused — %s", problem)
            return 0, False
        self._config_warned = None
        client = _sf.OpenSubtitlesClient(
            cfg["opensubtitles_api_key"],
            cfg["opensubtitles_username"],
            cfg["opensubtitles_password"],
        )
        languages = cfg.get("languages") or ["en"]

        state = self._load_state()
        retry = _take_retries()
        for rp in retry:
            state.pop(rp, None)
        if retry:
            self._save_state(state)
            _log.info("subtitle_fetch_agent: %d file(s) queued for a "
                      "fresh look", len(retry))
        # Rotating cursor over the whole library so we don't get stuck
        # re-scanning the alphabetically-first window forever. Each tick
        # scans WINDOW rows starting at the cursor, then advances (wrap
        # at end). Guarantees every entry is visited within ceil(total/
        # WINDOW) ticks; per-tick ffprobe cost is bounded by WINDOW.
        cursor = int(state.get("__cursor__", 0) or 0)
        candidates, total = self._select_candidates(offset=cursor,
                                                    window=_SCAN_WINDOW)
        # Files handed back go first, ahead of the rotating cursor.
        if retry:
            first = [rp for rp in retry if os.path.isfile(rp)]
            candidates = first + [c for c in candidates if c not in set(first)]
        now = datetime.datetime.utcnow()
        changed = 0
        attempts = 0
        blocked = False     # OpenSubtitles refused us this tick

        from krevon.library_io import LibraryIO
        io = LibraryIO()

        for realpath in candidates:
            if self._stop.is_set() or attempts >= _DEFAULT_PER_TICK_FILES_CAP:
                break
            if not realpath or not os.path.isfile(realpath):
                continue
            row_state = state.get(realpath) or {}
            status = row_state.get("status")
            if status == "done":
                continue
            if status in ("no_match", "failed"):
                try:
                    last = datetime.datetime.fromisoformat(
                        (row_state.get("attempted_at") or "").rstrip("Z"),
                    )
                except ValueError:
                    last = None
                if last and (now - last).total_seconds() < _FAILURE_RETRY_HOURS * 3600:
                    continue

            # Skip files that have PLAYER-PICKABLE subs — sidecar or
            # text-embedded. Image-only-sub files (PGS/VOBSUB) still
            # get a fetch attempt: text subs from OpenSubtitles are
            # higher quality than what the OCR agent could produce
            # locally, so we want the fetch path to win when possible.
            if _sf.has_player_pickable_subtitle(realpath):
                self._record(state, realpath, status="done", detail="already had text subs")
                self._save_state(state)
                continue

            # A subtitle is only checkable against the file's transcript;
            # fetched before one exists it's a blind guess (Stargate SG-1
            # S1: an uploader's pack shifted by one went on unchecked,
            # 2026-10-03). Wait for Whisper — not recorded, so the file
            # comes round again once it's transcribed.
            if _awaiting_transcript(realpath):
                continue

            # Pull library row for search keys + filename-derived query.
            row = io.get_entry_by_realpath(realpath)
            if row is None:
                self._record(state, realpath, status="failed", detail="row vanished")
                self._save_state(state)
                continue

            attempts += 1
            try:
                is_movie, tmdb_id, parent, sn, en = self._search_keys(row)
                q, yr = self._search_query(row)
                res = _sf.fetch_for(
                    realpath, languages=languages,
                    tmdb_id=tmdb_id, parent_tmdb_id=parent,
                    season=sn, episode=en, is_movie=is_movie,
                    client=client, query=q, year=yr,
                )
            except _sf.OpenSubtitlesError as e:
                # Quota / rate / auth — stop this tick, retry next.
                # Bouncing off our own login cooldown is expected and
                # quiet (INFO); a warning fires only when this tick
                # actually hit the limiter and CREATED the cooldown.
                if isinstance(e, _sf.OpenSubtitlesRateLimited) \
                        and not e.fresh:
                    _log.info("subtitle_fetch_agent: %s", e)
                elif isinstance(e, _sf.OpenSubtitlesConfigError):
                    kind = str(e).split(";")[0]
                    if kind != getattr(self, "_config_warned", None):
                        _log.warning("subtitle_fetch_agent: paused — %s", e)
                        self._config_warned = kind
                    else:
                        _log.info("subtitle_fetch_agent: paused — %s", e)
                else:
                    _log.warning(
                        "subtitle_fetch_agent: stopping early — %s", e)
                self._record(state, realpath, status="failed", detail=str(e))
                self._save_state(state)
                blocked = True
                break
            except Exception as e:  # noqa: BLE001
                self._record(state, realpath, status="failed", detail=str(e))
                self._save_state(state)
                continue

            outcomes = res.get("results", {})
            if res.get("fatal"):
                # fetch_for catches quota / rate / auth errors itself and
                # reports them here — the except above never saw them,
                # so an outage was taken for "OpenSubtitles has nothing"
                # and every file in the tick got a transcript subtitle
                # (review 2026-10-01). Stop; retry next tick.
                _log.info("subtitle_fetch_agent: stopping early — %s",
                          res["fatal"])
                self._record(state, realpath, status="failed",
                             detail=str(res["fatal"]))
                self._save_state(state)
                blocked = True
                break
            if any(v == "fetched" for v in outcomes.values()):
                self._record(state, realpath, status="done",
                             detail={"results": outcomes})
                changed += 1
                _log.info("subtitle_fetch_agent: fetched %s [%s]",
                          os.path.basename(realpath),
                          [k for k, v in outcomes.items() if v == "fetched"])
            elif any(v == "wrong_episode" for v in outcomes.values()):
                # Everything OpenSubtitles offered contradicted the file's
                # own dialogue: retrying daily would only spend quota on
                # the same wrong uploads. A manual fetch can still force it.
                self._record(state, realpath, status="done",
                             detail="rejected: subtitles found were for "
                                    "another episode")
            elif all(v in ("exists",) for v in outcomes.values() if v):
                self._record(state, realpath, status="done",
                             detail="all langs already had sidecar")
            else:
                # Mostly 'not_found' / 'no_link' / 'empty' — mark
                # no_match so we 24h-backoff this title.
                self._record(state, realpath, status="no_match",
                             detail={"results": outcomes})
            if outcomes and all(v in _NOTHING_USABLE
                                for v in outcomes.values()):
                # OpenSubtitles answered and had nothing usable: write
                # them from the file's own transcript (transcript_subs).
                # An error (network, quota) is not an answer.
                try:
                    from krevon import transcript_subs
                    if transcript_subs.write_for(realpath):
                        self._record(state, realpath, status="done",
                                     detail="written from transcript "
                                            "(OpenSubtitles had none)")
                        changed += 1
                except Exception as e:  # noqa: BLE001
                    _log.info("transcript subtitles for %s failed: %s",
                              os.path.basename(realpath), e)
            self._save_state(state)

        # Transcript-written subtitles: ask OpenSubtitles again about
        # the oldest-checked (monthly each); a real one that passes the
        # dialogue check replaces ours (transcript_subs.recheck).
        # Not while OpenSubtitles is refusing us (quota, login cooldown):
        # nothing would be asked, and the files would still be marked
        # "checked" for another month.
        try:
            if blocked:
                raise _RecheckSkipped()
            from krevon import transcript_subs
            from krevon.db_util import connect_db as _cdb
            from krevon.library_io import LibraryIO as _LIO
            _c = _cdb(_LIO().db_path)
            try:
                due = transcript_subs.due_for_recheck(_c, limit=2)
            finally:
                _c.close()
            for rp, lang in due:
                row = io.get_entry_by_realpath(rp)
                if row is None:
                    continue
                is_movie, tmdb_id, parent, sn, en = self._search_keys(row)
                q, yr = self._search_query(row)
                outcome = transcript_subs.recheck(
                    rp, lang, lambda: _sf.fetch_for(
                        rp, languages=[lang], tmdb_id=tmdb_id,
                        parent_tmdb_id=parent, season=sn, episode=en,
                        is_movie=is_movie, client=client, query=q, year=yr))
                if outcome == "upgraded":
                    changed += 1
                    _log.info("subtitle_fetch_agent: real subtitles replaced "
                              "the transcript ones for %s",
                              os.path.basename(rp))
        except _RecheckSkipped:
            pass
        except Exception as e:  # noqa: BLE001
            _log.info("subtitle_fetch_agent: transcript recheck: %s", e)

        # Advance the cursor past this window (wrap at the end) so the
        # next tick scans fresh rows. Saved even when nothing changed —
        # that's the whole point: forward progress regardless.
        if total > 0:
            next_cursor = cursor + _SCAN_WINDOW
            if next_cursor >= total:
                next_cursor = 0
            state["__cursor__"] = next_cursor
            self._save_state(state)
        return changed, True

    # ----- candidate selection (rotating window over the library) -----

    def _select_candidates(self, *, offset: int, window: int):
        """Return (realpaths, total_count). Ordered by stable `id` so
        the rotating cursor visits every row exactly once per sweep;
        new files (higher id) get picked up at the tail of a sweep."""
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

    # ----- helpers re-exported from library.py to keep this self-contained -----

    def _search_keys(self, row):
        is_movie = (row.get("category") == "movies")
        if is_movie:
            return True, None, None, None, None
        return (False, None, row.get("tmdb_show_id"),
                row.get("season_number"), row.get("episode_number"))

    def _search_query(self, row):
        # Inline the same logic library.py uses for movie title
        # cleanup so we don't import a private helper across modules.
        if row.get("category") != "movies":
            return ((row.get("show_title") or "").strip() or None, None)
        import os as _os
        import re as _re
        stop = {
            "1080p", "720p", "2160p", "4k", "480p", "bluray", "blu-ray",
            "brrip", "bdrip", "webrip", "web-dl", "webdl", "web", "hdrip",
            "dvdrip", "hdtv", "x264", "x265", "h264", "h265", "hevc",
            "avc", "aac", "ac3", "dts", "ddp5", "dd5", "5.1", "7.1",
            "hc", "hq", "remux", "proper", "repack", "extended", "uncut",
            "imax",
        }
        stem = _os.path.splitext(_os.path.basename(
            row.get("realpath") or ""))[0]
        words = _re.split(r"[.\s_]+", stem)
        out, yr = [], None
        for w in words:
            lw = w.lower().strip("()[]-")
            if _re.fullmatch(r"(19|20)\d{2}", lw):
                yr = int(lw)
                break
            if lw in stop:
                break
            if _re.fullmatch(r"s\d{1,3}(e|m|x)?\d{0,3}", lw) or \
               _re.fullmatch(r"(e|ep|m)\d{1,3}", lw):
                continue
            if w.strip("()[]-"):
                out.append(w.strip("()[]-"))
        query = " ".join(out).strip() or (row.get("title") or "").strip()
        if yr is None:
            try:
                yr = int(str(row.get("release_year") or "").strip()[:4])
            except (TypeError, ValueError):
                yr = None
        return (query or None, yr)


def start_singleton() -> SubtitleFetchAgent:
    with _Singleton.lock:
        if _Singleton.instance is None:
            _Singleton.instance = SubtitleFetchAgent()
        _Singleton.instance.start()
        return _Singleton.instance
