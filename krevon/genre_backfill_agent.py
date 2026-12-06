"""Background agent that backfills TMDB genres into library_entries.

Populates the `genres` column (JSON array of genre name strings) for
movies that don't have it yet, so the PPV channel + Movies page can
offer genre filtering. Movies-first (PPV is movies); TV episodes are
handled by the same mechanism later if/when we filter tv_shows.html.

Why an agent (not the scanner): the scanner's upsert path is fragile
and genre capture shouldn't risk it. This mirrors the D.1 image-cache
+ D.2 subtitle agents — periodic, idempotent, paced. Unlike those, it
needs NO state file: the work set is directly SQL-queryable
(`category='movies' AND genres IS NULL`), so the DB column is the
state. New movies arrive with NULL genres and get picked up on the
next pass automatically.

Resolution per movie:
  1. search_movie(filename stem) → cached TMDB match (gives tmdb_id)
  2. get_movie_details(tmdb_id) → full `genres: [{id,name}]` array
  3. write genres = JSON([names]) to the row

On a definitive TMDB response we always write (even "[]" for a movie
TMDB lists with no genres) so we don't re-query it forever. On an
API error / no match we leave genres NULL so a later pass retries.

Tunables in main_config.json under `genre_backfill`:
    {"enabled": true, "interval_seconds": 300,
     "per_tick_cap": 20, "startup_delay_seconds": 30}

2026-05-30, Phase D.4.
"""
from __future__ import annotations

import json
import logging
from krevon.agent_supervisor import supervised
import os
import threading
from typing import List, Optional, Tuple

_log = logging.getLogger("Krevon.genre_backfill_agent")

_DEFAULT_INTERVAL_SECONDS = 300
_DEFAULT_PER_TICK_CAP = 20
_DEFAULT_STARTUP_DELAY_SECONDS = 30


class _Singleton:
    instance: Optional["GenreBackfillAgent"] = None
    lock = threading.Lock()


class GenreBackfillAgent:

    def __init__(self):
        self._stop = threading.Event()
        # Set by nudge() after a scan adds titles, so their genres come
        # in seconds later rather than at the next 5-minute tick.
        self._wake = threading.Event()
        self._thread = threading.Thread(
            target=supervised(self._run, "genre_backfill_agent", self), name="genre-backfill-agent", daemon=True,
        )

    def start(self) -> None:
        if self._thread.is_alive():
            return
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def nudge(self) -> None:
        self._wake.set()

    # ----- main loop -----

    def _run(self) -> None:
        cfg = _load_config()
        if not cfg.get("enabled", True):
            _log.info("genre_backfill_agent: disabled via config")
            return
        delay = float(cfg.get("startup_delay_seconds",
                              _DEFAULT_STARTUP_DELAY_SECONDS))
        if delay > 0 and self._stop.wait(delay):
            return
        _log.info("genre_backfill_agent: started")
        idle_logged = False
        last_classify = 0.0
        while not self._stop.is_set():
            self._wake.clear()
            cfg = _load_config()
            if not cfg.get("enabled", True):
                if self._stop.wait(60):
                    return
                continue
            interval = max(60.0, float(cfg.get("interval_seconds",
                                               _DEFAULT_INTERVAL_SECONDS)))
            cap = max(1, int(cfg.get("per_tick_cap", _DEFAULT_PER_TICK_CAP)))
            try:
                did = self._tick(cap=cap)
                # TV shows ride the same tick (wired 2026-09-27 — the
                # one-shot D.4.3 backfill was never called after its
                # manual May run, so every show enriched since sat with
                # NULL genres and the detail page's toggles stayed dark).
                try:
                    did += backfill_tv_genres(cap=cap)
                except Exception as e:  # noqa: BLE001
                    _log.warning("tv genre backfill failed: %s", e)
                # Programming genres (genre tags): daily. Overrides in
                # tvshow.nfo files are adopted first — that's how a fresh
                # install gets them back. Provider signals are cached for
                # 30 days, so a run only calls out for new/stale shows.
                # Also as soon as there are shows nobody has classified:
                # on a new server the daily run has already gone by (with
                # an empty library) when the first scan finishes, and the
                # genres stayed empty until the next day.
                import time as _time
                due = _time.time() - last_classify > 86400
                if not due:
                    try:
                        from krevon import genre_classify
                        due = genre_classify.unsorted_shows() > 0
                    except Exception as e:  # noqa: BLE001
                        _log.debug("unsorted-shows check failed: %s", e)
                if due:
                    last_classify = _time.time()
                    try:
                        from krevon import genre_classify
                        adopted = genre_classify.import_nfo_overrides()
                        res = genre_classify.run()
                        _log.info("genre classification: %s%s", res,
                                  f", {adopted} override(s) from tvshow.nfo"
                                  if adopted else "")
                    except Exception as e:  # noqa: BLE001
                        _log.warning("genre classification failed: %s", e)
                if did == 0 and not idle_logged:
                    _log.info("genre_backfill_agent: caught up — no titles "
                              "with missing genres")
                    idle_logged = True
                elif did > 0:
                    idle_logged = False
            except Exception as e:  # noqa: BLE001
                _log.warning("genre_backfill_agent tick failed: %s", e)
            self._wake.wait(interval)
            if self._stop.is_set():
                return
        _log.info("genre_backfill_agent: stopped")

    def _tick(self, *, cap: int) -> int:
        """Backfill up to `cap` movies missing genres. Returns the
        number of rows written (success or definitive-empty)."""
        rows = self._select_missing(limit=cap)
        if not rows:
            return 0
        from krevon.server.api.tmdb_helper import get_tmdb_helper
        from krevon import tmdb_genres
        from krevon.library_io import LibraryIO
        helper = get_tmdb_helper()
        if not helper.is_configured():
            _log.info("genre_backfill_agent: TMDB not configured — idle")
            return 0
        io = LibraryIO()
        written = 0
        for realpath, title in rows:
            if self._stop.is_set():
                break
            names = self._resolve_genres(helper, tmdb_genres, realpath, title)
            if names is None:
                # API error / no match — leave NULL, retry next pass.
                continue
            try:
                io.update_entry_fields(realpath,
                                       {"genres": json.dumps(names)})
                written += 1
                if names:
                    _log.info("genre_backfill: %s → %s",
                              os.path.basename(realpath), names)
            except Exception as e:  # noqa: BLE001
                _log.warning("genre write failed for %s: %s", realpath, e)
        return written

    def _resolve_genres(self, helper, tmdb_genres, realpath: str,
                        title: Optional[str]) -> Optional[List[str]]:
        """Return a list of genre names (possibly empty) on a definitive
        TMDB response, or None on API error / no match (caller leaves
        the row NULL to retry)."""
        # Search by the clean TITLE first — it's the enriched, accurate
        # name and matches TMDB far better than a raw filename stem.
        # Mystic Pizza shipped as MYSTICPIZZA.mkv: the stem matched
        # nothing (TMDB needs the space), and a stem-first order let a
        # wrong/genre-less fallback win and get cached as a terminal
        # '[]'. Title-first ("Mystic Pizza") matches id 11191 →
        # Romance/Drama/Comedy. Stem is the fallback for the rare case
        # the title is blank/garbage.
        stem = os.path.splitext(os.path.basename(realpath or ""))[0]
        candidates = []
        if title:
            candidates.append(title)
        if stem and stem != title:
            candidates.append(stem)
        if not candidates:
            return None
        md = None
        for q in candidates:
            try:
                md = helper.search_movie(q)
            except Exception:  # noqa: BLE001
                md = None
            if md:
                break
        if not md:
            return None  # no TMDB match — retry later
        tmdb_id = md.get("tmdb_id")
        # If the cached search result already carries genre_ids, use
        # them (zero extra API call). Else pull full details.
        gids = md.get("genre_ids")
        if gids:
            return tmdb_genres.genre_names_for_ids(gids, kind="movie")
        if not tmdb_id:
            return None
        try:
            details = helper.get_movie_details(int(tmdb_id))
        except Exception:  # noqa: BLE001
            details = None
        if not details:
            return None  # transient — retry later
        return tmdb_genres.genre_names_from_detail(details.get("genres"))

    def _select_missing(self, *, limit: int) -> List[Tuple[str, Optional[str]]]:
        from krevon import db_util
        from krevon.library_io import LibraryIO
        io = LibraryIO()
        with db_util.connect_db(io.db_path) as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT realpath, title FROM library_entries "
                " WHERE category = 'movies' "
                "   AND realpath IS NOT NULL "
                "   AND (genres IS NULL OR genres = '') "
                " ORDER BY id "
                " LIMIT ?",
                (int(limit),),
            )
            rows = cur.fetchall()
            cur.close()
        return [(r[0], r[1]) for r in rows if r and r[0]]


def backfill_tv_genres(*, cap: Optional[int] = None) -> int:
    """One-shot backfill of TV-SHOW genres (D.4.3). Unlike movies (which
    fuzzy-search TMDB by title), every show carries a `tmdb_show_id`, so
    we go straight to /tv/{id} for its `genres` array (TV genre
    vocabulary — "Sci-Fi & Fantasy", "Action & Adventure", …) and write
    the JSON name-array onto EVERY episode row of that show (genres are
    show-level; list_shows aggregates them per derived_tag at read time).

    Idempotent: only touches shows where no episode has genres yet, so a
    re-run picks up only newly-added shows. Returns the number of shows
    written. Run it on the MASTER (the library DB lives there; players
    get genres via DB sync). `cap` limits the shows processed per call.
    """
    import time
    from krevon import db_util
    from krevon import tmdb_genres
    from krevon.library_io import LibraryIO
    from krevon.server.api.tmdb_helper import get_tmdb_helper

    helper = get_tmdb_helper()
    if not helper.is_configured():
        _log.info("backfill_tv_genres: TMDB not configured — skipping")
        return 0
    io = LibraryIO()
    # Same-show sync first (no API): newly-scanned episodes of an
    # existing show arrive with NULL genres while their siblings carry
    # the fetched array — and the missing-shows gate below skips any
    # show that has genres SOMEWHERE, so without this pass a show's
    # new episodes would stay unfilled forever. Genres are show-level;
    # copy the siblings' value onto the NULL rows.
    with db_util.connect_db(io.db_path) as conn:
        cur = conn.execute(
            "UPDATE library_entries SET genres = ("
            "   SELECT le2.genres FROM library_entries le2 "
            "    WHERE le2.category = 'shows' "
            "      AND le2.derived_tag = library_entries.derived_tag "
            "      AND le2.genres IS NOT NULL LIMIT 1) "
            " WHERE category = 'shows' AND genres IS NULL "
            "   AND derived_tag IS NOT NULL "
            "   AND EXISTS (SELECT 1 FROM library_entries le3 "
            "                WHERE le3.category = 'shows' "
            "                  AND le3.derived_tag = library_entries.derived_tag "
            "                  AND le3.genres IS NOT NULL)")
        if cur.rowcount:
            _log.info("backfill_tv_genres: synced genres onto %d new "
                      "episode row(s) from their shows", cur.rowcount)
        conn.commit()
    # Distinct shows where NO episode has genres yet (idempotent).
    # NULL = never fetched (fill it). '[]' = a decision — either TMDB
    # definitively lists no genres or the operator unchecked every
    # toggle in the editor — so the agent must NOT refill it, or a
    # manual clear would resurrect itself five minutes later.
    sql = (
        "SELECT derived_tag, MAX(tmdb_show_id) AS sid, MAX(show_title) AS st "
        "  FROM library_entries "
        " WHERE category = 'shows' AND derived_tag IS NOT NULL "
        " GROUP BY derived_tag "
        "HAVING MAX(CASE WHEN genres IS NOT NULL "
        "                THEN 1 ELSE 0 END) = 0 "
        " ORDER BY st "
    )
    if cap:
        sql += f" LIMIT {int(cap)}"
    with db_util.connect_db(io.db_path) as conn:
        cur = conn.cursor()
        cur.execute(sql)
        shows = cur.fetchall()
        cur.close()
    if not shows:
        # debug, not info — this runs every agent tick once caught up.
        _log.debug("backfill_tv_genres: caught up — all shows have genres")
        return 0
    written = 0
    for tag, sid, title in shows:
        names: Optional[List[str]] = None
        if sid:
            details = helper.get_tv_details(int(sid))
            if details is not None:
                names = tmdb_genres.genre_names_from_detail(details.get("genres"))
        elif title:
            # Rare fallback: no tmdb_show_id → TV search by title.
            try:
                res = helper.session.get(
                    "https://api.themoviedb.org/3/search/tv",
                    params={"api_key": helper.api_key, "query": title,
                            "language": "en-US"}, timeout=5)
                res.raise_for_status()
                hits = (res.json() or {}).get("results") or []
                if hits:
                    names = tmdb_genres.genre_names_for_ids(
                        hits[0].get("genre_ids") or [], kind="tv")
            except Exception:  # noqa: BLE001
                names = None
        if names is None:
            # API error / no match — leave NULL so a later run retries.
            continue
        try:
            with db_util.connect_db(io.db_path) as conn:
                conn.execute(
                    "UPDATE library_entries SET genres = ? "
                    " WHERE category = 'shows' AND derived_tag = ?",
                    (json.dumps(names), tag))
                conn.commit()
            written += 1
            _log.info("backfill_tv_genres: %s → %s", title, names)
        except Exception as e:  # noqa: BLE001
            _log.warning("backfill_tv_genres write failed for %s: %s", tag, e)
        time.sleep(0.05)   # gentle on the TMDB rate limit
    return written


def _load_config() -> dict:
    try:
        from krevon.station_io import StationIO
        mc = StationIO().load_main_config() or {}
        block = (mc.get("genre_backfill") or {}) if isinstance(mc, dict) else {}
        return block if isinstance(block, dict) else {}
    except Exception:
        return {}


def nudge() -> None:
    """A scan just added titles: fill their genres now. (2026-12-05: two
    movies added by hand had no genres for up to 5 minutes, so the
    detail page's genre toggles were all off until a manual TMDB
    refresh.)"""
    inst = _Singleton.instance
    if inst is not None:
        inst.nudge()


def start_singleton() -> GenreBackfillAgent:
    with _Singleton.lock:
        if _Singleton.instance is None:
            _Singleton.instance = GenreBackfillAgent()
        _Singleton.instance.start()
        return _Singleton.instance
