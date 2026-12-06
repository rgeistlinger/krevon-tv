"""LibraryRescanAgent — periodic background rescan of library_roots.

Part of the Programming Overlay v1.5 move toward a self-maintaining
system. The user's vision (2026-04-22): "the user shouldnt even have
to worry about these channels." Universal library version:

  - Runs on a timer (default every hour, configurable via
    main_config.json key `library_rescan_interval_seconds`)
  - Walks every configured library_root via LibraryScanner.scan()
  - Automatically picks up new files and prunes deletions
  - No action needed from the user unless they want the scan sooner,
    in which case the Library admin page still has a manual trigger

This agent is standard-station-focused — it does nothing for PPV or
web stations (they're either library-indexed via the Movies root or
have their own UI-time scan).

Design notes mirror airtime_credit_agent:
  - Daemon thread, sleep-loop
  - Idempotent start/stop
  - Per-tick try/except so one bad tick can't kill the agent
  - Status snapshot exposed for a future portal endpoint
"""

from __future__ import annotations

import datetime
import logging
from krevon.agent_supervisor import supervised
import os
import threading
import time
from typing import Any, Dict, Optional

_log = logging.getLogger("Krevon.library_agent")


class LibraryRescanAgent:
    """Single-instance periodic library scanner. Idempotent start/stop."""

    DEFAULT_INTERVAL_SECONDS = 3600  # 1 hour

    def __init__(self, interval_seconds: Optional[int] = None):
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._interval_seconds = interval_seconds or self._resolve_interval()
        self._state_lock = threading.Lock()
        self._state: Dict[str, Any] = {
            "running": False,
            "last_tick_at": None,
            "last_action_at": None,
            "last_summary": None,
            "lifetime_scans": 0,
            "last_tick_duration_ms": None,
            "last_error": None,
            "interval_seconds": self._interval_seconds,
        }

    @staticmethod
    def _resolve_interval() -> int:
        try:
            from krevon.station_manager import StationManager
            conf = StationManager().server_conf
            return int(conf.get(
                "library_rescan_interval_seconds",
                LibraryRescanAgent.DEFAULT_INTERVAL_SECONDS,
            ))
        except Exception:
            return LibraryRescanAgent.DEFAULT_INTERVAL_SECONDS

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=supervised(self._run, "library_agent", self),
            name="krevon-library-rescan",
            daemon=True,
        )
        with self._state_lock:
            self._state["running"] = True
        self._thread.start()
        _log.info(
            "Library rescan agent started (tick every %ds)",
            self._interval_seconds,
        )

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=10)
        with self._state_lock:
            self._state["running"] = False

    def status(self) -> Dict[str, Any]:
        with self._state_lock:
            return dict(self._state)

    # ------------------------------------------------------------------
    # Tick loop
    # ------------------------------------------------------------------

    def _run(self) -> None:
        # Wait one interval on startup before the first scan so a
        # fresh master boot doesn't immediately take a second to
        # walk every file (manual rebuild on the library page, or
        # the first hour's auto-rescan, will handle it).
        #
        # Exception: if the library is completely empty AND setup is
        # complete, scan immediately. This gets a fresh install
        # populated without requiring the admin to find the Rebuild
        # button. Skipping the scan during setup_required is
        # important: library_roots are still pointing at schema
        # defaults at that point, so the scan would walk the wrong
        # paths + populate the DB with wrong-path entries that the
        # post-wizard restart's empty-library check would then
        # incorrectly skip past. Seen on prod-test
        # 2026-05-01: 392 entries got indexed under
        # /app/media/movies + /app/media/commercials (lowercase
        # defaults) before the wizard wrote the user's actual
        # /app/media/Movies + /app/media/Commercials mappings.
        try:
            from krevon import setup_state
            if setup_state.is_setup_required():
                _log.info(
                    "Setup not complete — skipping initial library scan; "
                    "will run on next agent tick after setup finishes",
                )
            elif self._library_is_empty():
                _log.info("Library is empty at startup — running initial scan with first-scan TMDB budget")
                self._tick(first_scan=True)
        except Exception as e:  # noqa: BLE001
            _log.warning("Initial empty-library check failed: %s", e)

        while not self._stop_event.is_set():
            if self._stop_event.wait(self._interval_seconds):
                return
            tick_start = time.monotonic()
            try:
                summary = self._tick()
                with self._state_lock:
                    now_iso = (
                        datetime.datetime.now().isoformat(timespec="seconds")
                    )
                    self._state["last_tick_at"] = now_iso
                    self._state["last_summary"] = summary
                    self._state["last_tick_duration_ms"] = int(
                        (time.monotonic() - tick_start) * 1000
                    )
                    self._state["last_error"] = None
                    if summary and (summary.get("added") or summary.get("orphans_deleted")):
                        self._state["last_action_at"] = now_iso
                    self._state["lifetime_scans"] += 1
            except Exception as e:  # noqa: BLE001
                _log.exception("Library rescan tick failed: %s", e)
                with self._state_lock:
                    self._state["last_error"] = repr(e)

    def _tick(self, *, first_scan: bool = False) -> Dict[str, Any]:
        """Run one scan + enrichment cycle.

        ``first_scan=True`` means this is the post-wizard initial
        population — the library was empty before this tick. Use the
        higher `library_live_tmdb_first_scan_budget` (default 5000)
        for both the scanner's inline movie TMDB calls AND the
        post-scan TV enrichment, so a fresh install gets every show
        + movie enriched in one swing. Subsequent hourly ticks pass
        first_scan=False and stay throttled to the steady-state cap.
        """
        from krevon.library_scanner import LibraryScanner
        from krevon.station_manager import StationManager
        conf = StationManager().server_conf or {}
        if first_scan:
            try:
                budget = int(conf.get("library_live_tmdb_first_scan_budget", 5000))
            except (TypeError, ValueError):
                budget = 5000
            scanner = LibraryScanner(live_tmdb_budget=budget)
        else:
            scanner = LibraryScanner()
        summary = scanner.scan(prune_orphans=True, progress_trigger="agent")
        _log.info(
            "Library rescan tick: total=%s added=%s updated=%s orphans=%s",
            summary.get("total_entries"),
            summary.get("added"),
            summary.get("updated"),
            summary.get("orphans_deleted"),
        )

        # TV show enrichment doesn't run inside scanner.scan() — that
        # only handles the inline movies/specials TMDB pull. TV needs
        # the per-show + per-episode lookup in library_enrich.py. Run
        # it here so a freshly-dropped show gets metadata on the same
        # tick as the file scan picked it up. On a first-scan tick we
        # blow through the entire unenriched backlog in one swing; on
        # subsequent steady-state ticks we throttle to the per-scan cap.
        try:
            self._enrich_tv_after_scan(summary, first_scan=first_scan)
        except Exception as e:  # noqa: BLE001
            _log.exception("TV enrichment after scan failed (non-fatal): %s", e)

        # Shows dropped straight into TV Shows (not through incoming)
        # get their slot duration from their episodes too.
        try:
            from krevon import show_duration
            show_duration.fill_missing()
        except Exception as e:  # noqa: BLE001
            _log.info("slot durations after scan failed (non-fatal): %s", e)

        # First-scan ONLY: also auto-trigger MusicBrainz cover art for
        # every music artist + IGDB enrichment for every game system.
        # Goal (2026-05-02 prod cutover): the user opens the
        # admin portal to a fully-enriched library — TV posters,
        # movie covers, game cover art, and album cover.jpg files
        # next to MP3s — and only has to clean up mismatches /
        # unmatched items. Steady-state ticks stay focused on the
        # incremental TV+movie path; bulk music + games enrichment
        # are too I/O-heavy to repeat hourly.
        if first_scan:
            try:
                self._enrich_music_after_first_scan()
            except Exception as e:  # noqa: BLE001
                _log.exception("Music enrichment after first scan failed (non-fatal): %s", e)
            try:
                self._enrich_games_after_first_scan()
            except Exception as e:  # noqa: BLE001
                _log.exception("Games enrichment after first scan failed (non-fatal): %s", e)

        # Auto-derive chapter markers for files added by THIS scan
        # tick. Steady-state ticks should be ~free: only files whose
        # library_entries.created_at is at-or-after the scan's start
        # time get processed. This keeps the auto-trigger from
        # grinding the whole unscanned backlog every hour — the
        # operator does that intentionally via the admin button if
        # they want to.
        # Fire-and-forget: returns immediately if a pass is already
        # running (e.g. operator-triggered manual detect from admin UI).
        #
        # Env opt-out: `KREVON_CHAPTER_AUTO_DETECT=0` disables the
        # auto-trigger entirely. Used on test / v2test deployments where
        # ~hour-long ffmpeg batches every scan tick add real CPU load
        # for no real-world benefit (the test container's chapter cache
        # doesn't power any operator-facing channel). The admin UI's
        # manual `Detect Chapters` button still works — `chapter_worker.
        # run_pass_async(trigger="manual")` doesn't consult this flag.
        if os.environ.get("KREVON_CHAPTER_AUTO_DETECT", "1") == "0":
            _log.info(
                "Chapter auto-derive trigger DISABLED via "
                "KREVON_CHAPTER_AUTO_DETECT=0 (admin UI button still works)"
            )
        else:
            try:
                self._chapter_auto_detect(summary)
            except Exception as e:  # noqa: BLE001
                _log.exception("Chapter auto-derive trigger failed (non-fatal): %s", e)

        return summary

    @staticmethod
    def _chapter_auto_detect(summary: Any, now: Optional[datetime.datetime] = None) -> Optional[bool]:
        """Start chapter detection for what this scan added.

        With ``chapter_detection.overnight_only`` (main_config.json; the
        light profile sets it on a small server) it runs only inside the
        night window (krevon/overnight.py): a scan outside it starts
        nothing, and a scan inside it takes every file of the last week
        that has no chapters yet — the files the daytime scans added —
        and stops when the window closes. Files already done are skipped
        by the pass itself. Returns what run_pass_async returned, None
        when nothing was started."""
        from krevon import chapter_worker, overnight
        from krevon.station_io import StationIO
        try:
            mc = StationIO().load_main_config() or {}
        except Exception:  # noqa: BLE001
            mc = {}
        block = mc.get("chapter_detection") if isinstance(mc, dict) else None
        block = block if isinstance(block, dict) else {}
        since_iso = summary.get("scan_started_at_utc") if isinstance(summary, dict) else None
        stop_at = None
        if overnight.hours(block) is not None:
            if not overnight.is_open(block, now):
                _log.debug("chapter detection waits for the night window (%s)",
                           overnight.describe(block))
                return None
            week_ago = (datetime.datetime.now(datetime.timezone.utc)
                        - datetime.timedelta(days=7))
            since_iso = week_ago.strftime("%Y-%m-%d %H:%M:%S")
            ends = overnight.closes_at(block, now)
            stop_at = ends.timestamp() if ends is not None else None
        return chapter_worker.run_pass_async(
            force=False,
            trigger="auto",
            only_added_since=since_iso,
            stop_at=stop_at,
        )

    @staticmethod
    def _enrich_tv_after_scan(scan_summary: Dict[str, Any], *,
                              first_scan: bool = False) -> None:
        """Run library_enrich on the shows category after a scan tick.
        Idempotent (only touches unenriched rows). Skipped entirely if
        disabled via config or if the scan added/updated zero show rows
        AND there are no unenriched ones lingering (cheap pre-check).

        ``first_scan`` swaps the budget cap to the much-bigger
        first-scan budget so a fresh install enriches every show in
        one shot instead of dripping at the steady-state rate."""
        from krevon.station_manager import StationManager
        conf = StationManager().server_conf or {}
        if not bool(conf.get("library_live_tmdb_enabled", True)):
            return
        budget_key = (
            "library_live_tmdb_first_scan_budget" if first_scan
            else "library_live_tmdb_budget_per_scan"
        )
        default = 5000 if first_scan else 100
        try:
            limit = int(conf.get(budget_key, default))
        except Exception:
            limit = default
        if limit <= 0:
            return

        # Cheap pre-check: any unenriched shows rows?
        from krevon.library_io import LibraryIO
        io = LibraryIO()
        unenriched = io.list_unenriched_features(category="shows")
        if not unenriched:
            return

        from krevon.library_enrich import enrich_library
        result = enrich_library(category="shows", limit=limit)
        _log.info(
            "TV enrichment: examined=%s enriched=%s unchanged=%s posters=%s errors=%s",
            result.get("total_examined"),
            result.get("enriched"),
            result.get("unchanged"),
            result.get("season_posters_added"),
            len(result.get("errors") or []),
        )

    @staticmethod
    def _enrich_music_after_first_scan() -> None:
        """Sweep MusicBrainz enrichment for every distinct artist in
        the music library. Each call drops a `cover.jpg` next to the
        album's MP3s (so Plex / Jellyfin / mpv pick it up via cover-art-
        auto) AND writes a per-track row hash into runtime/music_art/
        for the web UI. Per-artist throttled internally
        (music_enricher._throttle: ~1s between MusicBrainz calls).

        Skips silently when no music tracks exist OR no artists need
        enriching. Catches per-artist failures so one bad artist
        (e.g. spell-bombed name with no MB match) doesn't kill the
        whole sweep."""
        try:
            from krevon.library_io import LibraryIO
            io = LibraryIO()
            # list_artists is paginated; pull all in chunks. The
            # response shape is {total, artists: [{artist, artist_key,
            # track_count, album_count, poster_url, ...}, ...]}.
            all_artists: list[str] = []
            offset = 0
            chunk = 200
            while True:
                page = io.list_artists(offset=offset, limit=chunk)
                rows = page.get("artists") if isinstance(page, dict) else None
                if not rows:
                    break
                for r in rows:
                    name = (r.get("artist") or r.get("artist_key") or "").strip()
                    if name:
                        all_artists.append(name)
                if len(rows) < chunk:
                    break
                offset += chunk
        except Exception as e:  # noqa: BLE001
            _log.warning("first-scan music enrichment: artist enumeration failed: %s", e)
            return
        if not all_artists:
            _log.info("first-scan music enrichment: no artists found, skipping")
            return
        _log.info(
            "first-scan music enrichment: starting sweep of %d artists",
            len(all_artists),
        )
        from krevon import music_enricher
        succeeded = 0
        skipped = 0
        for name in all_artists:
            try:
                # enrich_artist's return dict shape:
                # {artist, examined_albums, fetched_art, skipped_no_match,
                #  errors, musicbrainz_artist_id}. fetched_art > 0 means
                # at least one album got cover art.
                result = music_enricher.enrich_artist(name)
                if result and int(result.get("fetched_art") or 0) > 0:
                    succeeded += 1
                else:
                    skipped += 1
            except Exception as e:  # noqa: BLE001
                skipped += 1
                _log.debug("music enrich failed for %r (non-fatal): %s", name, e)
        _log.info(
            "first-scan music enrichment: done — %d succeeded, %d skipped",
            succeeded, skipped,
        )

    @staticmethod
    def _enrich_games_after_first_scan() -> None:
        """Sweep IGDB enrichment for every game system that has
        unenriched entries. Same goal as the TV/movie/music sweeps:
        the user opens the admin portal to a fully-enriched library.

        Pre-check: if IGDB credentials aren't configured (the wizard
        skips the step on a non-gaming install), bail with an INFO
        log. No reason to log scary errors for an operator who never
        set credentials — the games library still shows filenames,
        they just don't get cover art.

        Per system: loops calling `bulk_enrich_one_system_pass` until
        either (a) no unenriched rows remain or (b) no progress was
        made on the last pass (avoids infinite loop on rows IGDB
        can't match)."""
        try:
            from krevon import secrets_store
            if secrets_store.get_igdb_credentials() is None:
                _log.info("first-scan games enrichment: no IGDB credentials, skipping")
                return
        except Exception as e:  # noqa: BLE001
            _log.warning("first-scan games enrichment: IGDB cred check failed: %s", e)
            return

        try:
            from krevon.library_io import LibraryIO
            io = LibraryIO()
            systems = [s.get("system") for s in io.list_game_systems()
                       if s.get("system") and s.get("game_count")]
        except Exception as e:  # noqa: BLE001
            _log.warning("first-scan games enrichment: system enumeration failed: %s", e)
            return
        if not systems:
            _log.info("first-scan games enrichment: no game systems found, skipping")
            return
        _log.info(
            "first-scan games enrichment: starting sweep of %d systems: %s",
            len(systems), systems,
        )

        for sys_slug in systems:
            try:
                LibraryRescanAgent._drain_unenriched_games_for_system(sys_slug)
            except Exception as e:  # noqa: BLE001
                _log.exception(
                    "first-scan games enrichment: %s failed (non-fatal): %s",
                    sys_slug, e,
                )

    @staticmethod
    def _drain_unenriched_games_for_system(sys_slug: str, *,
                                           batch_size: int = 100,
                                           max_total: int = 5000) -> None:
        """Loop the IGDB bulk enrichment per system until nothing
        remains or the batch makes no progress. Mirrors the body of
        the /library/games/enrich-system FastAPI endpoint without
        the HTTP wrapper. Bounded by max_total so a runaway library
        doesn't burn the whole TMDB+IGDB budget on one pass."""
        from krevon import igdb_client
        from krevon.library_io import LibraryIO
        import os as _os
        from datetime import datetime as _dt
        io = LibraryIO()
        total_succeeded = 0
        total_skipped = 0
        total_failed = 0
        attempts = 0
        while attempts < max_total:
            candidates = io.list_unenriched_games(system=sys_slug, limit=batch_size)
            if not candidates:
                break
            made_progress_this_batch = False
            for game in candidates:
                attempts += 1
                if attempts > max_total:
                    break
                realpath = game.get("realpath")
                if not realpath:
                    total_skipped += 1
                    continue
                try:
                    result = igdb_client.fetch_for_filename(
                        filename=_os.path.basename(realpath),
                        system_slug=sys_slug,
                        auto_pick_top=True,
                    )
                except igdb_client.IgdbAuthError as e:
                    _log.warning("first-scan games enrichment: IGDB auth: %s — aborting", e)
                    return
                except igdb_client.IgdbApiError as e:
                    total_failed += 1
                    _log.debug("IGDB API error on %s: %s", realpath, e)
                    igdb_client.bulk_enrich_pause()
                    continue
                preview = result.get("preview")
                if not preview:
                    total_skipped += 1
                    igdb_client.bulk_enrich_pause()
                    continue
                fields: dict = {
                    "metadata_source": "igdb",
                    "metadata_fetched_at": _dt.now().isoformat(timespec="seconds"),
                }
                for k in ("title", "description", "release_year", "image_url", "igdb_game_id"):
                    if preview.get(k):
                        fields[k] = preview[k]
                try:
                    io.update_entry_fields(realpath, fields)
                    total_succeeded += 1
                    made_progress_this_batch = True
                except Exception as e:  # noqa: BLE001
                    total_failed += 1
                    _log.debug("DB write failed for %s: %s", realpath, e)
                igdb_client.bulk_enrich_pause()
            if not made_progress_this_batch:
                # Every row in this batch was un-matchable; further
                # passes would re-process the same set forever.
                break
        _log.info(
            "first-scan games enrichment: %s done — %d succeeded, %d skipped (no match), %d failed",
            sys_slug, total_succeeded, total_skipped, total_failed,
        )

    @staticmethod
    def _library_is_empty() -> bool:
        """Fast check — is library_entries completely empty?"""
        try:
            from krevon.library_io import LibraryIO
            return LibraryIO().count_entries() == 0
        except Exception:
            return False


# Module-level singleton (same pattern as other agents)
_singleton: Optional[LibraryRescanAgent] = None
_singleton_lock = __import__("threading").Lock()


def start_singleton() -> LibraryRescanAgent:
    """Idempotent — returns the running singleton, starting it if needed.

    Lock-guarded: previously two startup paths (uvicorn lifespan +
    api router init) could both pass the `_singleton is None` check
    and create two agent threads. Caught by code-review pass 2026-05-03.
    """
    global _singleton
    with _singleton_lock:
        if _singleton is None:
            _singleton = LibraryRescanAgent()
            _singleton.start()
        elif _singleton._thread is None or not _singleton._thread.is_alive():
            _singleton.start()
        return _singleton


def get_singleton() -> Optional[LibraryRescanAgent]:
    return _singleton
