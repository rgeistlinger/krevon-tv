"""Background daemon that backfills the local TMDB image cache.

Periodically scans library_entries for image references that still
point at TMDB (episode_still_path with no leading /library/, or
show_poster_url that's an absolute https://image.tmdb.org URL),
downloads them, and rewrites the column to the corresponding
master-served /library/... URL. After the agent has caught up,
no in-browser playback or grid view needs internet access.

Behavior posture mirrors the other long-running agents
(airtime_credit_agent, schedule_extender_agent):

  - One singleton daemon thread per process.
  - Master-only (player boxes don't enrich library metadata).
  - Single-threaded image downloads — never more than one in
    flight at a time. TMDB's CDN is fast enough that this isn't a
    bottleneck, and serialising prevents the agent from competing
    with the on-demand HLS encoders for bandwidth.
  - Per-tick cap so a freshly-rescanned 5000-episode library
    doesn't try to backfill in one shot.

After each pass the same thread runs krevon/tmdb_refresh.py, which
fetches again what has been kept for close to TMDB's six-month limit
(settings: ``tmdb_refresh`` in main_config.json).

Tunables live in main_config.json under ``tmdb_image_cache``:

    {
      "interval_seconds": 300,       // run every N seconds
      "per_tick_image_cap": 50,      // max downloads per tick
      "startup_delay_seconds": 30
    }

2026-05-21, Phase D.1.
"""
from __future__ import annotations

import logging
from krevon.agent_supervisor import supervised
import sqlite3
import threading
import time
from typing import Optional

_log = logging.getLogger("Krevon.tmdb_image_cache_agent")


# Defaults — only used when main_config has no tmdb_image_cache block.
_DEFAULT_INTERVAL_SECONDS = 300
_DEFAULT_PER_TICK_IMAGE_CAP = 50
_DEFAULT_STARTUP_DELAY_SECONDS = 30


class _Singleton:
    instance: Optional["TmdbImageCacheAgent"] = None
    lock = threading.Lock()


class TmdbImageCacheAgent:
    """Daemon thread that walks library_entries and caches TMDB
    images locally. Start via `start_singleton()`."""

    def __init__(self):
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=supervised(self._run, "tmdb_image_cache_agent", self),
            name="tmdb-image-cache-agent",
            daemon=True,
        )

    # ----- public API -----

    def start(self) -> None:
        if self._thread.is_alive():
            return
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    # ----- main loop -----

    def _run(self) -> None:
        cfg = _load_config()
        startup_delay = float(cfg.get("startup_delay_seconds",
                                       _DEFAULT_STARTUP_DELAY_SECONDS))
        if startup_delay > 0:
            if self._stop.wait(startup_delay):
                return
        _log.info("tmdb_image_cache_agent: started")
        while not self._stop.is_set():
            # Re-read config each tick so an operator tweak to
            # interval / cap takes effect without a restart.
            cfg = _load_config()
            interval = max(30.0, float(cfg.get("interval_seconds",
                                               _DEFAULT_INTERVAL_SECONDS)))
            cap = max(1, int(cfg.get("per_tick_image_cap",
                                     _DEFAULT_PER_TICK_IMAGE_CAP)))
            try:
                self._tick(cap=cap)
            except Exception as e:  # noqa: BLE001
                _log.warning("tmdb_image_cache_agent tick failed: %s", e)
            # Fetch again what is getting old: TMDB's terms allow six
            # months (release review 2026-11-28). It has its own limits
            # per run and per hour, and does nothing without a key, while
            # the master is busy, or when nothing is due.
            try:
                from krevon import tmdb_refresh
                tmdb_refresh.run_once(should_stop=self._stop.is_set)
            except Exception as e:  # noqa: BLE001
                _log.warning("TMDB refresh step failed: %s", e)
            if self._stop.wait(interval):
                return
        _log.info("tmdb_image_cache_agent: stopped")

    def _tick(self, *, cap: int) -> None:
        """One pass: collect up to `cap` pending images, download each,
        update the DB. Stops early if cap is hit."""
        from krevon.library_io import LibraryIO
        from krevon import tmdb_image_cache

        io = LibraryIO()
        remaining = cap

        # Episode stills first — usually the larger backlog.
        remaining = self._cache_episode_stills(io, tmdb_image_cache, remaining)
        if remaining <= 0:
            return
        # Show posters second — one per show, much smaller set.
        remaining = self._cache_show_posters(io, tmdb_image_cache, remaining)
        # Movie posters and backdrops last (copied by image; the rows keep
        # their TMDB addresses — tmdb_image_cache.local_url_for).
        self._cache_movie_images(io, tmdb_image_cache, remaining)

    def _cache_episode_stills(self, io, image_cache_mod, remaining: int) -> int:
        """Find rows whose episode_still_path is a TMDB partial path
        (leading slash but NOT /library/), cache them locally, update
        the column. Returns the remaining cap after this pass."""
        if remaining <= 0:
            return 0
        rows = _select_pending_episode_stills(io, limit=remaining)
        if not rows:
            return remaining
        cached = 0
        for realpath, tmdb_path in rows:
            if self._stop.is_set() or remaining <= 0:
                break
            res = image_cache_mod.cache_episode_still_for_realpath(
                realpath, tmdb_path, io,
            )
            remaining -= 1
            if res:
                cached += 1
        if cached:
            _log.info("tmdb_image_cache_agent: cached %d episode still(s)",
                      cached)
        return remaining

    def _cache_show_posters(self, io, image_cache_mod, remaining: int) -> int:
        if remaining <= 0:
            return 0
        rows = _select_pending_show_posters(io, limit=remaining)
        if not rows:
            return remaining
        cached = 0
        for tmdb_show_id, tmdb_url in rows:
            if self._stop.is_set() or remaining <= 0:
                break
            res = image_cache_mod.cache_show_poster(
                tmdb_show_id, tmdb_url, io,
            )
            remaining -= 1
            if res:
                cached += 1
        if cached:
            _log.info("tmdb_image_cache_agent: cached %d show poster(s)",
                      cached)
        return remaining


    def _cache_movie_images(self, io, image_cache_mod, remaining: int) -> int:
        """Copy the TMDB posters and backdrops movies point at that have no
        copy yet, then fetch again copies nearing TMDB's six months (the
        refresh age), and drop copies nothing points at any more once they
        are that old."""
        import os
        import time as _time
        from krevon import tmdb_refresh
        urls = _select_movie_image_urls(io)
        wanted = {image_cache_mod.tmdb_image_key(u): u for u in urls}
        wanted.pop(None, None)
        max_age = float(tmdb_refresh.settings().get("max_age_days", 150)) * 86400
        now = _time.time()
        missing, stale = [], []
        for key, url in wanted.items():
            path = image_cache_mod.local_tmdb_image_path(key)
            if path is None:
                missing.append(url)
            else:
                try:
                    if now - os.path.getmtime(path) > max_age:
                        stale.append(url)
                except OSError:
                    missing.append(url)
        cached = 0
        for url in missing + stale:
            if self._stop.is_set() or remaining <= 0:
                break
            remaining -= 1
            if image_cache_mod.cache_tmdb_image(url):
                cached += 1
        if cached:
            _log.info("tmdb_image_cache_agent: cached %d movie poster/backdrop image(s)", cached)
        try:
            for entry in os.scandir(image_cache_mod.TMDB_IMAGE_DIR):
                key = os.path.splitext(entry.name)[0]
                if key in wanted or entry.name.startswith("."):
                    continue
                if now - entry.stat().st_mtime > max_age:
                    os.remove(entry.path)
        except OSError:
            pass
        return remaining


# ----------------------------------------------------------------------
# DB selection helpers
# ----------------------------------------------------------------------


def _select_movie_image_urls(io) -> list:
    """Every distinct TMDB address in image_url / movie_backdrop_path
    (movie posters and backdrops)."""
    from krevon import db_util
    out = set()
    with db_util.connect_db(io.db_path) as conn:
        cur = conn.cursor()
        for column in ("image_url", "movie_backdrop_path"):
            try:
                cur.execute(f"SELECT DISTINCT {column} FROM library_entries "
                            f" WHERE {column} LIKE 'https://image.tmdb.org/%'")
            except Exception:  # noqa: BLE001 — a library without the column
                continue
            out.update(r[0] for r in cur.fetchall() if r[0])
        cur.close()
    return sorted(out)


def _select_pending_episode_stills(io, *, limit: int):
    """Return up to `limit` (realpath, episode_still_path) tuples
    where the path is a TMDB partial (leading slash, NOT /library/,
    NOT http(s)://). Distinct on realpath so we never enqueue the
    same row twice in one tick.

    LibraryIO doesn't have a method for this — the agent is the only
    consumer — so we go direct to the sqlite connection.
    """
    from krevon import db_util
    sql = (
        "SELECT realpath, episode_still_path "
        "  FROM library_entries "
        " WHERE episode_still_path IS NOT NULL "
        "   AND episode_still_path <> '' "
        "   AND substr(episode_still_path, 1, 1) = '/' "
        "   AND substr(episode_still_path, 1, 9) <> '/library/' "
        "   AND realpath IS NOT NULL "
        " LIMIT ?"
    )
    with db_util.connect_db(io.db_path) as conn:
        cur = conn.cursor()
        cur.execute(sql, (int(limit),))
        rows = cur.fetchall()
        cur.close()
    return [(r[0], r[1]) for r in rows]


def _select_pending_show_posters(io, *, limit: int):
    """Return up to `limit` (tmdb_show_id, show_poster_url) tuples
    where the URL is an absolute TMDB CDN URL (so we know we can
    download + replace it). DISTINCT on tmdb_show_id since the
    column is replicated across every episode row of a show."""
    from krevon import db_util
    sql = (
        "SELECT tmdb_show_id, MIN(show_poster_url) "
        "  FROM library_entries "
        " WHERE show_poster_url LIKE 'https://image.tmdb.org/%' "
        "   AND tmdb_show_id IS NOT NULL "
        " GROUP BY tmdb_show_id "
        " LIMIT ?"
    )
    with db_util.connect_db(io.db_path) as conn:
        cur = conn.cursor()
        cur.execute(sql, (int(limit),))
        rows = cur.fetchall()
        cur.close()
    return [(int(r[0]), r[1]) for r in rows]


# ----------------------------------------------------------------------
# Config + entry point
# ----------------------------------------------------------------------


def _load_config() -> dict:
    """Read tmdb_image_cache block out of main_config.json. Returns
    {} on any failure — defaults kick in at the call site."""
    try:
        from krevon.station_io import StationIO
        mc = StationIO().load_main_config() or {}
        block = (mc.get("tmdb_image_cache") or {}) if isinstance(mc, dict) else {}
        return block if isinstance(block, dict) else {}
    except Exception:
        return {}


def start_singleton() -> TmdbImageCacheAgent:
    """Module-level helper for headless_server.py — pattern matches
    airtime_credit_agent + schedule_extender_agent."""
    with _Singleton.lock:
        if _Singleton.instance is None:
            _Singleton.instance = TmdbImageCacheAgent()
        _Singleton.instance.start()
        return _Singleton.instance
