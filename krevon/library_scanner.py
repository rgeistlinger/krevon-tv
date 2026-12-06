"""LibraryScanner — walks configured library_roots and populates
library_entries. The single source of file-derived metadata for
standard stations.

Replaces the per-station `Catalog._scan_directory` flow for standard
stations. Web stations keep their per-station scans.

How it walks
------------
For each (category, root) pair from main_config.json's library_roots:

  - Walk the root recursively
  - For every video/audio file:
      - Compute realpath (resolves symlinks — important because
        catalog/* are usually symlinks into the media volume)
      - derived_tag = name of the immediate subdirectory under
        the root. So `catalog/tv/Golden_Girls/S03/E14.mp4` →
        derived_tag = "Golden_Girls". Files at the root level
        (e.g. `catalog/movies/MyMovie.mp4`) → derived_tag = None
        (movies typically aren't tagged by directory).
      - content_type from category mapping:
          shows / movies / specials → "feature"
          commercials → "commercial"
          bumps → "bump"
          (anything unknown → "feature" + a warning)
      - title via title_resolver (NFO → TMDB cache → cleaned basename)
      - duration via MediaProcessor._get_duration (ffprobe)
  - upsert_entry into library_entries
  - After all roots are walked, delete_orphans removes rows whose
    files disappeared from disk between scans

The scan is idempotent. Re-running picks up new files, refreshes
modified files, prunes deleted files.
"""

from __future__ import annotations

import logging
import os
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from krevon.library_io import LibraryIO
from krevon.media_path import to_library_path
from krevon.media_processor import MediaProcessor
from krevon.station_manager import StationManager

# Held by the scan running now (LibraryScanner.scan). Re-entrant: a scan
# that starts another from inside itself must not wait on itself.
_SCAN_LOCK = threading.RLock()

# (category, root) pairs already warned about as "mounted but empty"
# this process: the hourly scan logs it once as a WARNING, then INFO
# until the folder holds media again.
_EMPTY_ROOT_WARNED: set = set()


_log = logging.getLogger("Krevon.library_scanner")


# Category → content_type mapping. New library_roots categories that
# aren't here default to "feature" with a warning logged once per
# scan so the maintainer knows to add a mapping.
_CATEGORY_TO_CONTENT_TYPE = {
    "shows":       "feature",
    "movies":      "feature",
    "specials":    "feature",
    "commercials": "commercial",
    "bumps":       "bump",
    # NOTE: 'Bumpers' (the coming-up-next agent's output root,
    # library_roots["Bumpers"]) is deliberately ABSENT here — it is
    # EXCLUDED from scanning entirely in scan() (ephemeral agent render
    # output, not curated content). Do NOT add it back: mapping it to
    # 'bump' leaks per-station timestamped bumpers into the break pool
    # → off-air (regression 301c595, 2026-07-10).
    "music":       "feature",
    "games":       "game",
    # Adult content category. Walled off behind a PIN-gated admin page;
    # default-excluded from every regular library/scheduler surface
    # via library_io.ADULT_CATEGORY. Treated as a feature for content_type
    # purposes but the category column is what the filters key on.
    "adult":       "feature",
    # Loop-station catch-all category. Operators point loop stations
    # at folders outside the standard movies/shows/specials/etc.
    # taxonomy (e.g. punk videos, vintage commercials someone wants
    # on a dedicated channel) and the scanner picks them up under
    # `other`. Content-type "feature" is right — these play as
    # standalone items, no commercial pool / bump / chapter behavior.
    "other":       "feature",
}


# Extensions the scanner picks up. Mirrors MediaProcessor.VIDEO_FORMATS
# so the library matches what the existing catalog scanner finds.
# Includes legacy/handheld containers (.3gp, .mpg, .mpeg, .ts) that
# show up in old TV captures and converted commercials — all
# ffmpeg-supported, so mpv plays them on both Linux and Mac.
_VIDEO_EXTENSIONS = {".mp4", ".m4v", ".mkv", ".mov", ".avi", ".webm",
                     ".wmv", ".flv", ".3gp", ".mpg", ".mpeg", ".ts"}
_AUDIO_EXTENSIONS = {".mp3", ".m4a", ".wav", ".flac", ".ogg", ".aac"}
# ROM extensions for games library — covers the common retro consoles
# a typical NAS holds + a few extras for future-proofing. We DON'T
# extract duration (no ffprobe — ROMs aren't time-based media), and
# the player engine (libretro) handles the actual file read; the
# scanner just registers existence + name + system.
_ROM_EXTENSIONS = {
    # Single-ROM zips. Mesen + most other libretro cores handle .zip
    # natively (auto-detect + extract internally). System inference
    # comes from parent dir, not extension, so /games/snes/Foo.zip
    # lands correctly as system='snes'. Multi-ROM zips would land as
    # one entry and the core picks whichever ROM it sees first —
    # acceptable for the common 1-zip-1-game pattern.
    ".zip",
    ".nes",            # Nintendo Entertainment System
    ".sfc", ".smc",    # Super Nintendo
    ".gen", ".smd", ".md", ".bin",  # Sega Genesis / Mega Drive
    ".sms", ".gg",     # Sega Master System / Game Gear
    ".n64", ".v64", ".z64",  # Nintendo 64
    ".gb", ".gbc",     # Game Boy / Color
    ".gba",            # Game Boy Advance
    ".pce",            # PC Engine / TurboGrafx-16
    ".a26",            # Atari 2600
    ".a78",            # Atari 7800
    ".lnx",            # Atari Lynx
    ".ngp", ".ngc",    # Neo Geo Pocket
    ".ws", ".wsc",     # WonderSwan
    ".col",            # ColecoVision
    ".int",            # Intellivision
    ".vec",            # Vectrex
    ".o2", ".bin",     # Odyssey²  (.bin overlap with Genesis is fine — system column disambiguates)
    ".iso", ".cue", ".chd",  # CD-based: PSX, PCE-CD, Saturn, etc.
    ".pbp",            # PSP / PSX-on-PSP
}


# Categories that benefit from live TMDB movie-style lookups during a
# scan. TV shows are intentionally excluded — they go through the
# library_enrich.py episode-lookup pass which uses TMDB's /search/tv
# + episode endpoints (different shape than search/movie). Commercials
# and bumps shouldn't waste TMDB lookups on themselves.
_LIVE_TMDB_CATEGORIES = {"movies", "specials"}

# Directory names that are NEVER content — created by the host OS or
# its tooling for thumbnail/metadata caching, trash, etc. We refuse to
# descend into them OR index any file within them. Without this filter,
# Synology DSM's @eaDir thumbnail caches show up as their own
# library_folders rows (2026-05-09: @eaDir folders inside library
# folders were being picked up and should be ignored).
#
# Match is done by *basename* — so any folder literally named "@eaDir"
# at any depth is skipped, regardless of its parent path. Same for the
# macOS equivalents that operators on Mac volumes occasionally produce.
_IGNORED_DIR_NAMES = frozenset({
    "@eaDir",         # Synology DSM (Photo Station, etc.) metadata cache
    ".AppleDouble",   # macOS metadata sidecar dir on non-HFS+ filesystems
    ".DS_Store",      # macOS Finder per-folder UI state (occasionally a dir)
    ".thumbs",        # generic thumbnail cache convention
    "Thumbs.db",      # Windows thumbnail cache (file, but worth noting)
    "@Recycle",       # Synology recycle bin
    "@Recently-Snapshot",  # Synology snapshot virtual folder
    ".trashes",       # macOS trash
    ".Trash",         # macOS user trash
    "$RECYCLE.BIN",   # Windows
    "lost+found",     # Linux ext fsck recovery
    # Krevon's own commercial cull/quarantine sink lives INSIDE the
    # commercials library root (a dated `.commercial_quarantine/<date>/`
    # sibling so culls are recoverable). It MUST NOT be re-indexed — a
    # library scan that descends into it re-adds every culled clip as a
    # phantom commercial (2026-06-05: 606 culled clips reappeared
    # after a scan). Basename match prunes it at any depth.
    ".commercial_quarantine",
    # Swapped-out originals of a transcode. On the Mac and Windows
    # servers a library folder outside the media folder keeps its own,
    # inside it (media_path.media_folder_of).
    ".transcode_quarantine",
})


SETTLE_SECONDS_DEFAULT = 120


def still_being_written(path: str, settle_seconds: float,
                        now: Optional[float] = None,
                        probe_seconds: float = 2.0) -> bool:
    """True while `path` is still being copied in.

    A file whose mtime is older than `settle_seconds` is done. A file
    touched more recently is watched for `probe_seconds`: an upload in
    progress grows (every write bumps size and mtime), a finished file
    doesn't. The first version waited out the whole settle window, which
    broke the everyday "drop a bumper in, scan, rebuild" flow
    (2026-09-30: a bumper saved 54 s before a manual scan was skipped).
    A file that can't be stat'ed isn't reported as in-progress — the
    caller's own error handling covers it."""
    if settle_seconds <= 0:
        return False
    try:
        st = os.stat(path)
    except OSError:
        return False
    import time as _time
    # Uploaders (macOS Finder over SMB among them) stamp the ORIGINAL
    # modification time on the copy, so mtime can say "yesterday" for a
    # file still arriving. ctime can't be set by a client — it moves on
    # every write — so recency is judged on the newer of the two.
    newest = max(st.st_mtime, st.st_ctime)
    if ((now if now is not None else _time.time()) - newest) >= settle_seconds:
        return False
    if probe_seconds > 0:
        _time.sleep(probe_seconds)
    try:
        st2 = os.stat(path)
    except OSError:
        return False
    return (st2.st_size != st.st_size
            or abs(st2.st_mtime - st.st_mtime) > 1e-6
            or abs(st2.st_ctime - st.st_ctime) > 1e-6)


_FOLLOWUP: Dict[str, Any] = {"timer": None, "categories": set()}
_FOLLOWUP_LOCK = threading.Lock()


def _schedule_settle_followup(categories: List[str],
                              settle_seconds: float) -> None:
    """One pending re-scan (per process) of the categories that had
    still-copying files, a minute after they could have settled. A scan
    that still finds copying files schedules the next one itself."""
    with _FOLLOWUP_LOCK:
        _FOLLOWUP["categories"].update(categories)
        t = _FOLLOWUP["timer"]
        if t is not None and t.is_alive():
            return
        t = threading.Timer(float(settle_seconds) + 60,
                            _run_settle_followup)
        t.daemon = True
        _FOLLOWUP["timer"] = t
        t.start()
    _log.info("Files still copying in %s — rescanning in %.0fs",
              sorted(categories), float(settle_seconds) + 60)


def _run_settle_followup() -> None:
    with _FOLLOWUP_LOCK:
        cats = sorted(_FOLLOWUP["categories"])
        _FOLLOWUP["categories"] = set()
        _FOLLOWUP["timer"] = None
    try:
        summary = LibraryScanner().scan(categories=cats,
                                        progress_trigger="settle-followup")
        _log.info("Settle follow-up scan %s: added=%s updated=%s "
                  "still copying=%s", cats, summary.get("added"),
                  summary.get("updated"), summary.get("settling"))
        if "shows" in cats and (summary.get("added") or summary.get("updated")):
            from krevon.library_agent import LibraryRescanAgent
            LibraryRescanAgent._enrich_tv_after_scan(summary)
    except Exception as e:  # noqa: BLE001
        _log.warning("Settle follow-up scan failed: %s", e)


def forget_derived_data(db_path: str, realpath: str) -> Dict[str, int]:
    """Drop what the agents derived from a file's old contents (it was
    replaced in place), so they redo it from the new bytes. Returns rows
    removed per table."""
    from krevon.db_util import connect_db
    from krevon.transcode_swap import _delete_metadata_keyed_by_path
    conn = connect_db(db_path)
    out: Dict[str, int] = {}
    try:
        cur = conn.cursor()
        row = cur.execute("SELECT path FROM library_entries WHERE realpath = ?",
                          (realpath,)).fetchone()
        rel = row[0] if row else realpath
        out.update(_delete_metadata_keyed_by_path(cur, realpath, rel))
        for table in ("transcripts_index", "content_verify", "break_judgments"):
            try:
                cur.execute(f"DELETE FROM {table} WHERE path = ?", (realpath,))
                out[table] = cur.rowcount
            except Exception:  # noqa: BLE001 — table not created yet
                pass
        conn.commit()
    finally:
        conn.close()
    _log.info("%s changed on disk — derived data reset: %s", realpath,
              {k: v for k, v in out.items() if v})
    return out


def _renumber_unsettled() -> bool:
    import glob
    return bool(glob.glob(os.path.join("runtime", "renumber_journal_*.json")))


def _confirmed_gone(path: str) -> bool:
    try:
        os.stat(path)
        return False
    except FileNotFoundError:
        return True
    except OSError:
        return False


class LibraryScanner:
    """Walks library_roots and populates library_entries.

    Stateful only across a single scan() call (collects per-scan
    counters for the summary). Safe to instantiate per-call.
    """

    def __init__(self, library_roots: Optional[Dict[str, str]] = None,
                 io: Optional[LibraryIO] = None,
                 *,
                 live_tmdb_enabled: Optional[bool] = None,
                 live_tmdb_budget: Optional[int] = None):
        if library_roots is None:
            library_roots = StationManager().server_conf.get("library_roots", {})
        self.library_roots = dict(library_roots)
        self.io = io or LibraryIO()

        # Live-TMDB policy. When True (default per config), the scanner
        # will make on-the-fly TMDB /search/movie calls for movie + special
        # rows that have no NFO sibling AND no cache entry. Each successful
        # call warms the local cache so future ticks (and other clients
        # like the PPV editor) can read the same data without another
        # network round-trip. Bounded per-scan by `live_tmdb_budget` so
        # we don't pummel the TMDB API; leftovers carry over to the next
        # hourly tick.
        #
        # Two budget tiers exist (added 2026-05-02 after the default
        # proved too small on a prod cutover with 1,714 movies):
        #
        #   * library_live_tmdb_budget_per_scan (default 100) — the
        #     steady-state per-hourly-tick budget. A long-running install
        #     drips through new content politely.
        #
        #   * library_live_tmdb_first_scan_budget (default 5000) — used
        #     by callers who pass `live_tmdb_budget=...` explicitly. The
        #     library_agent passes this value when it detects the
        #     library was empty before this scan, so a fresh wizard-driven
        #     install enriches its entire backlog in one shot rather than
        #     dripping at 25 (or 100) per hour for a week.
        #
        # When live_tmdb_budget is None, fall back to the steady-state
        # config key. Direct-instantiation callers (manual rebuild,
        # ad-hoc tooling) get the steady-state cap unless they override.
        conf = StationManager().server_conf
        if live_tmdb_enabled is None:
            live_tmdb_enabled = bool(conf.get("library_live_tmdb_enabled", True))
        if live_tmdb_budget is None:
            try:
                live_tmdb_budget = int(conf.get("library_live_tmdb_budget_per_scan", 100))
            except (TypeError, ValueError):
                live_tmdb_budget = 100
        self._live_tmdb_enabled = bool(live_tmdb_enabled)
        self._live_tmdb_budget = max(0, int(live_tmdb_budget))
        self._live_tmdb_initial_budget = self._live_tmdb_budget

        # Content fingerprint (partial_hash) toggle — off by default,
        # opt-in via /library/settings or main_config.json. When on,
        # the scanner computes a sha1 of (head 64KB || tail 64KB || size)
        # for every new INSERT and for any existing row whose
        # partial_hash is still NULL. reconcile_renames uses this as a
        # tiebreaker when (size, mtime) ambiguity arises.
        # Read straight from main_config.json — `server_conf` strips
        # extras during the Pydantic round-trip and `library` is not
        # a declared model field.
        self._partial_hash_enabled = False
        try:
            from krevon.station_io import StationIO
            mc = StationIO().load_main_config() or {}
            self._partial_hash_enabled = bool(
                ((mc.get("library") or {}).get("partial_hash_enabled")) or False
            )
        except Exception:
            pass

        # Files still being copied in are left alone until they've gone
        # this long without a write (main_config library.settle_seconds).
        # An .mkv (and many .mp4s) carries its full duration in the
        # header, so a half-copied episode probes as complete: it was
        # imported, transcribed and scheduled mid-upload
        # (2026-09-30: the library should not need someone watching it).
        # 120s clears NFS attribute caching (~60s) with room to spare.
        self._settle_seconds = SETTLE_SECONDS_DEFAULT
        try:
            v = ((mc.get("library") or {}).get("settle_seconds"))
            if v is not None:
                self._settle_seconds = max(0, int(v))
        except Exception:
            pass

        # per-scan counters
        self._added = 0
        self._updated = 0
        self._skipped = 0
        self._unchanged = 0  # incremental fast-path hits (size+mtime match → ffprobe/meta skipped)
        self._settling = 0   # files skipped because they're still being written
        self._failed: List[Tuple[str, str]] = []
        self._unknown_categories: set = set()
        self._live_tmdb_attempted = 0
        self._live_tmdb_hit = 0
        self._live_tmdb_miss = 0
        self._live_tmdb_deferred = 0  # rows that wanted a fetch but budget was exhausted

        # Phase 1 of KREVON_GLOBAL_TAGS rollout: per-scan cache of
        # folder_path → folder_id so we don't run a SELECT-then-
        # INSERT-or-UPDATE round trip per FILE. The cache is populated
        # lazily in _index_file the first time each unique folder is
        # touched, then reused for every subsequent file under that
        # folder. Reset at the start of every scan (in scan()) so a
        # long-lived scanner instance picks up DB-side changes between
        # scans (e.g. an admin manually edited a library_folders row
        # between scans — unlikely but possible).
        self._folder_id_cache: Dict[str, str] = {}

    # ------------------------------------------------------------------

    def scan(self, **kwargs) -> Dict[str, object]:
        """One scan at a time, server-wide (see _scan for the scan
        itself). The hourly rescan, the portal's Update Library and the
        small scans after a retire or an upload used to run side by
        side: two writers then raced on the same folders ("UNIQUE
        constraint failed: library_folders.current_path") and kept each
        other locked out (2026-11-30, the Windows server's first full
        scan). A scan that finds another running waits for it."""
        if not _SCAN_LOCK.acquire(blocking=False):
            _log.info("Library scan waiting: another scan is running")
            _SCAN_LOCK.acquire()
        try:
            return self._scan(**kwargs)
        finally:
            _SCAN_LOCK.release()

    def _scan(self, *, prune_orphans: bool = True,
              categories: Optional[List[str]] = None,
              progress_trigger: str = "manual",
              force: bool = False,
              force_prune: bool = False) -> Dict[str, object]:
        """Walk configured library_roots + populate the library.

        Returns a summary dict suitable for surfacing back through the
        REST API (counts + list of failures + which categories had
        no mapping).

        ``prune_orphans=True`` deletes library_entries rows whose
        files weren't seen during this scan; pass False during
        partial-scan testing. Note: when ``categories`` is set,
        prune is automatically scoped to ONLY those categories — we
        never delete rows from a category we didn't scan.

        ``categories`` (default None) restricts the scan to the
        named library_roots keys (e.g. ``["movies"]``). Useful when
        the user knows they just dropped a movie in and doesn't
        want to wait for a full TV-shows re-scan.
        """
        # MUST be UTC AND back-dated by a second to match SQLite's
        # CURRENT_TIMESTAMP (which is what upsert_entry stores in
        # last_seen_at).
        #
        # Two pitfalls this guards against:
        #
        #   1. TZ: datetime.now() returns local time but
        #      CURRENT_TIMESTAMP is UTC. With a non-UTC system TZ
        #      the WHERE last_seen_at < ? string compare goes wrong
        #      by the local offset and orphan deletion silently
        #      no-ops on actual orphans.
        #
        #   2. Precision: Python datetimes include microseconds;
        #      CURRENT_TIMESTAMP truncates to seconds. If the scan
        #      finishes in the same wall-clock second it started in
        #      (small library, fast disk), brand-new rows end up with
        #      last_seen_at = "...23:00:05" while scan_started_at =
        #      "...23:00:05.123456" — and "...05" < "...05.123456"
        #      lexicographically → the just-inserted rows get pruned
        #      as if they were orphans! Truncating microseconds AND
        #      subtracting one second guarantees scan_started_at is
        #      strictly less than every CURRENT_TIMESTAMP captured
        #      during the upsert pass.
        #
        # (Both bugs surfaced 2026-04-23: the TZ bug masked the
        # precision bug for years; fixing TZ revealed the precision
        # one when 19 freshly-added commercials all got pruned.)
        scan_started_at = (
            datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
            - timedelta(seconds=1)
        )
        # Reset per-scan counters
        self._added = 0
        self._updated = 0
        self._skipped = 0
        self._unchanged = 0
        self._settling = 0
        self._force_full = bool(force)
        self._failed = []
        self._unknown_categories = set()
        self._live_tmdb_attempted = 0
        self._live_tmdb_hit = 0
        self._live_tmdb_miss = 0
        self._live_tmdb_deferred = 0
        # Phase 1 of KREVON_GLOBAL_TAGS rollout: reset folder-id cache
        # so a long-lived scanner instance picks up any DB-side mutation
        # to library_folders that happened between scans.
        self._folder_id_cache = {}
        # Per-scan budget refresh — re-read so a long-lived scanner
        # instance starts each scan with a fresh quota.
        self._live_tmdb_budget = self._live_tmdb_initial_budget

        self._never_set_up = set()
        self._empty_roots = set()
        self._force_prune = bool(force_prune)
        if not self.library_roots:
            _log.info("no library folders are set up yet — nothing to scan")
            empty_summary = self._summary(scan_started_at, orphans_deleted=0)
            try:
                from krevon import scan_progress as _sp
                p = _sp.get()
                p.start_scan(categories=[], trigger=progress_trigger)
                p.finish_scan(summary={
                    "total_entries": empty_summary.get("total_entries"),
                    "added": 0, "updated": 0, "skipped": 0, "orphans_deleted": 0,
                    "scanned_categories": [],
                })
            except Exception:
                pass
            return empty_summary

        # Filter to requested categories (if any). Unknown categories
        # are recorded so the summary can warn the caller.
        if categories:
            requested = set(categories)
            scoped = {k: v for k, v in self.library_roots.items() if k in requested}
            unknown = requested - set(self.library_roots.keys())
            if unknown:
                _log.warning("scan: requested categories %s have no library_roots mapping",
                             sorted(unknown))
            roots_to_scan = scoped
        else:
            roots_to_scan = self.library_roots

        # Never scan the coming-up-next bumper root. library_roots["Bumpers"]
        # (coming_up_bumper.BUMPER_ROOT_BASENAME) is an agent-managed, EPHEMERAL
        # render dir — declared as a library_root ONLY so media/Bumpers/... paths
        # resolve + forward to HTTP players. It is NOT curated content: scanning
        # it minted a phantom "Bumpers" library category of rotating timestamped
        # files (orphan churn in the admin) and, until 9b17bbd, let them leak into
        # the break pool → off-air (2026-07-10). Those files are consumed via the
        # catalog's next/ index + on-demand render, NEVER via library_entries, so
        # excluding them here is safe and keeps them invisible as intended.
        from krevon.coming_up_bumper import ROOT_KEYS
        roots_to_scan = {k: v for k, v in roots_to_scan.items()
                         if k not in ROOT_KEYS}

        # Publish scan start to the progress singleton so the wizard's
        # post-submit screen + the library admin's Rebuild button can
        # poll a status endpoint and render incremental counts. The
        # singleton coalesces concurrent scans (last writer wins) — in
        # practice only one runs at a time because LibraryIO writes
        # serialize at the SQLite layer.
        from krevon import scan_progress as _scan_progress
        progress = _scan_progress.get()
        progress.start_scan(
            categories=list(roots_to_scan.keys()),
            trigger=progress_trigger,
        )
        self._progress = progress

        # Categories whose root was ACTUALLY walked this scan. A root
        # that's unreachable (NFS flap, unmounted disk, typo'd path) is
        # skipped by _scan_root — its rows' last_seen_at never update,
        # so it MUST be excluded from orphan pruning below or a
        # transient mount outage mass-deletes the whole category (and
        # baked schedules then reference orphaned dbids).
        walked_categories: list = []

        for category, root in roots_to_scan.items():
            # `games/` is now scanned (was previously skipped). Each
            # ROM under library_roots.games/<system>/<file.ext> gets a
            # row with category='games' and `system` set to the
            # immediate subfolder. The libretro player engine handles
            # the actual ROM read; the scanner just registers presence
            # + name + system so the Games library page can browse them.
            try:
                progress.category_started(category)
            except Exception:
                pass

            # Phase 1.7 of KREVON_GLOBAL_TAGS rollout (2026-05-09):
            # create a CATEGORY-ROOT library_folders row for the library
            # root itself. Without this, flat-category content (Movies,
            # Commercials, Adult — files directly under media/<cat>/
            # with no subfolder) can't be folder_ref'd from a tag rule
            # because there's no folder identity for "all movies."
            #
            # The category-root folder uses derived_tag = the category
            # name (title-cased) — semantically "this folder is the
            # entirety of category X." Files inside it that DON'T
            # already have a folder_id (i.e. weren't picked up by the
            # immediate-subfolder rule) get stamped with this folder's
            # id via the existing backfill_entry_folder_ids pass.
            #
            # Cached in _folder_id_cache so per-file work in _scan_root
            # uses the cache hit instead of re-upserting per dir.
            if root and os.path.isdir(root):
                # As its files' realpaths name it, so the folder rows and
                # the entries agree on a linked folder or a mapped drive
                # (which realpath turns into \\\\server\\share on Windows);
                # they disagreed, every folder looked renamed after every
                # scan, and consolidate_folders_post_scan walked paths
                # that couldn't reach the folder's depth (2026-12-01).
                root_abs = os.path.realpath(os.path.abspath(root))
                cat_folder_id = None
                cached = self._folder_id_cache.get(root_abs)
                if cached is not None:
                    cat_folder_id = cached
                else:
                    try:
                        cat_folder_id = self.io.upsert_folder(
                            current_path=root_abs,
                            derived_tag=category[0].upper() + category[1:],
                        )
                        self._folder_id_cache[root_abs] = cat_folder_id
                    except Exception as e:  # noqa: BLE001
                        _log.warning(
                            "Phase1.7 category-root upsert_folder failed "
                            "for %s (%s): %s",
                            category, root_abs, e,
                        )

            if self._scan_root(category, root):
                walked_categories.append(category)
            try:
                progress.category_finished(category)
            except Exception:
                pass

        skipped_categories = [c for c in roots_to_scan.keys()
                              if c not in walked_categories]
        # Still skipped (and so still excluded from pruning below) — but a
        # category that was never set up is not an outage to warn about.
        # An empty mount point already logged its own line in _scan_root.
        outage = [c for c in skipped_categories if c not in self._never_set_up
                  and c not in self._empty_roots]
        if outage:
            skipped_for_log = outage
            _log.warning(
                "%d library root(s) unreachable this scan (%s) — their "
                "categories are EXCLUDED from rename-reconcile and orphan "
                "pruning so a transient mount outage can't delete their rows",
                len(skipped_for_log), ", ".join(sorted(skipped_for_log)))

        # Reconcile renames BEFORE pruning. Files that moved or got
        # renamed produce an orphan row at the old realpath plus a
        # new row at the new realpath; (file_size, mtime) pairs them
        # up and we relink in place so the dbid + every reference
        # to it (liquid_blocks.content_json, sequences, overrides)
        # stays valid. Whatever can't be uniquely paired is left
        # alive for the manual /library/reconcile UI to resolve.
        reconcile_summary: Dict[str, Any] = {"relinked": [], "ambiguous": [], "unmatched_count": 0}
        if prune_orphans and walked_categories:
            try:
                reconcile_summary = self.io.reconcile_renames(
                    scan_started_at,
                    # Scope to what was actually walked: an unreachable
                    # root's rows all look "orphaned" and could mis-pair.
                    categories=(walked_categories
                                if (categories or skipped_categories)
                                else None),
                )
                if reconcile_summary["relinked"]:
                    _log.info("Reconciled %d rename(s) — relinked existing dbids to new paths",
                              len(reconcile_summary["relinked"]))
                if reconcile_summary["ambiguous"]:
                    _log.info("Queued %d ambiguous orphan(s) for manual reconciliation",
                              len(reconcile_summary["ambiguous"]))
            except Exception as e:  # noqa: BLE001
                _log.warning("Rename reconciliation failed (non-fatal): %s", e)

        orphans_deleted = 0
        if prune_orphans and walked_categories:
            # Remember which files are about to be pruned so their
            # sequence places go with them (a file deleted by hand used
            # to stay in its sequences until a schedule rebuild).
            orphan_rows = self._orphan_rows(
                scan_started_at,
                walked_categories if (categories or skipped_categories)
                else None)
            pruned_paths = [p for p, _c in orphan_rows]
            # Files in a folder the owner replaced in Library Admin go
            # like deleted files; the guard weighs only the rest.
            from krevon import replaced_roots
            guarded = [p for p in pruned_paths if not replaced_roots.covers(p)]
            if len(guarded) < len(pruned_paths):
                _log.info("Letting go of %d entr(ies) in replaced library "
                          "folders", len(pruned_paths) - len(guarded))
            if not force_prune and self._prune_too_big(
                    guarded, walked_categories):
                pruned_paths = []
                walked_categories = []
            elif pruned_paths and _renumber_unsettled():
                # A cut-off renumber still has files under temp names
                # (the scan skips them): their rows must survive until
                # recovery puts the files back (review 2026-10-01).
                _log.warning("Not pruning: an interrupted renumber is "
                             "unsettled (runtime/renumber_journal_*.json)")
                pruned_paths = []
                walked_categories = []
            if walked_categories and not force_prune:
                # Per category too: a whole category vanishing at once
                # (a drive whose mount point still holds a stray file)
                # is a storage fault, however small next to the rest.
                guarded_set = set(guarded)
                lost: Dict[str, int] = {}
                for p, c in orphan_rows:
                    if p in guarded_set:
                        lost[c] = lost.get(c, 0) + 1
                emptied = self._categories_nearly_emptied(
                    lost, walked_categories)
                if emptied:
                    walked_categories = [c for c in walked_categories
                                         if c not in emptied]
                    # Forces the scoped prune below.
                    skipped_categories = list(skipped_categories) + emptied
                    pruned_paths = [p for p, c in orphan_rows
                                    if c not in emptied]
        if prune_orphans and walked_categories:
            try:
                if categories or skipped_categories:
                    # Scoped prune: only touch rows in the categories
                    # we actually WALKED. Otherwise a partial scan would
                    # wipe TV rows when only Movies was rebuilt — and an
                    # unreachable root's category would be mass-pruned.
                    orphans_deleted = self.io.delete_orphans_in_categories(
                        scan_started_at, walked_categories,
                    )
                else:
                    orphans_deleted = self.io.delete_orphans(scan_started_at)
                if orphans_deleted:
                    _log.info("Pruned %d orphan library entries (files no longer on disk)",
                              orphans_deleted)
                    self._forget_pruned(pruned_paths)
                from krevon import replaced_roots
                replaced_roots.forget(walked_categories)
            except Exception as e:  # noqa: BLE001
                _log.warning("Orphan prune failed (non-fatal): %s", e)

        # Phase 1 of KREVON_GLOBAL_TAGS rollout (2026-05-09):
        # consolidate library_folders rows that didn't get last_seen-bumped
        # during this scan. Two cases the consolidation handles:
        #   1. The scanner saw a renamed folder as a NEW path and INSERTed
        #      a duplicate library_folders row. The original (pre-rename)
        #      row's UUID is preserved by repointing the new row's entries
        #      back to it and dropping the duplicate. UUID is the
        #      identity primitive; preserving it across renames is the
        #      whole point.
        #   2. A folder is genuinely gone (no entries reference it). Drop
        #      the row.
        # Then build_show_identities walks TV-category folders and creates/
        # updates library_shows rows. Both passes are pure scaffolding in
        # Phase 1 — nothing reads the resulting tables yet. They're here
        # so the scaffolding accumulates real data we can rehearse against
        # before Phase 3 wires consumers.
        folder_consolidation: Dict[str, Any] = {}
        show_identity_summary: Dict[str, Any] = {}
        try:
            folder_consolidation = self.io.consolidate_folders_post_scan(scan_started_at)
            if folder_consolidation.get("renamed"):
                _log.info(
                    "Phase1 folders: consolidated %d folder rename(s)",
                    len(folder_consolidation["renamed"]),
                )
            if folder_consolidation.get("deleted_orphan_folders"):
                _log.info(
                    "Phase1 folders: deleted %d orphaned folder row(s)",
                    folder_consolidation["deleted_orphan_folders"],
                )
            if folder_consolidation.get("duplicates_collapsed"):
                _log.info(
                    "Phase1 folders: collapsed %d rename-duplicate folder row(s)",
                    folder_consolidation["duplicates_collapsed"],
                )
            if folder_consolidation.get("inconsistent"):
                _log.warning(
                    "Phase1 folders: %d folder(s) had entries spanning "
                    "multiple parents — left untouched (see consolidation "
                    "summary in scan log for diagnostics)",
                    len(folder_consolidation["inconsistent"]),
                )
        except Exception as e:  # noqa: BLE001
            _log.warning(
                "Phase1 folder consolidation failed (non-fatal): %s", e,
            )
            folder_consolidation = {"error": str(e)}

        # Phase 1: backfill folder_id on entries the incremental fast-path
        # skipped. The fast-path returns early on size+mtime match and
        # never reaches our folder_id stamp in _index_file, so the first
        # post-deploy scan would leave existing rows with folder_id=NULL
        # even though their folder is now in library_folders. This pass
        # walks library_folders and stamps folder_id on every NULL entry
        # whose realpath sits under the folder. Idempotent — subsequent
        # scans no-op for entries that already have folder_id set.
        folder_backfill_summary: Dict[str, Any] = {}
        try:
            folder_backfill_summary = self.io.backfill_entry_folder_ids()
            if folder_backfill_summary.get("entries_stamped"):
                _log.info(
                    "Phase1 folders: backfilled folder_id on %d entry/entries "
                    "(fast-path skipped on incremental scan)",
                    folder_backfill_summary["entries_stamped"],
                )
        except Exception as e:  # noqa: BLE001
            _log.warning(
                "Phase1 folder_id backfill failed (non-fatal): %s", e,
            )
            folder_backfill_summary = {"error": str(e)}

        try:
            show_identity_summary = self.io.build_show_identities()
            if show_identity_summary.get("tmdb_anchored") or show_identity_summary.get("folder_anchored"):
                _log.info(
                    "Phase1 shows: built %d TMDB-anchored + %d folder-anchored show identities",
                    show_identity_summary.get("tmdb_anchored", 0),
                    show_identity_summary.get("folder_anchored", 0),
                )
        except Exception as e:  # noqa: BLE001
            _log.warning(
                "Phase1 show identity build failed (non-fatal): %s", e,
            )
            show_identity_summary = {"error": str(e)}

        scan_summary = self._summary(scan_started_at, orphans_deleted=orphans_deleted,
                                     scanned_categories=list(roots_to_scan.keys()))
        scan_summary["reconcile"] = reconcile_summary
        scan_summary["phase1_folders"] = folder_consolidation
        scan_summary["phase1_folder_backfill"] = folder_backfill_summary
        scan_summary["phase1_shows"] = show_identity_summary

        # Post-scan cleanup: sweep stale show entries from genres.json
        # AND repair future liquid_blocks that point at orphaned content.
        # Both passes only do work if the scan actually pruned something
        # (orphans_deleted > 0); otherwise they're cheap no-ops.
        # Still run on every scan as a defensive sweep — covers manual
        # disk edits the scanner didn't trigger.
        try:
            from krevon.library_post_scan import run_post_scan_cleanup
            # Pass the relinked list through so post_scan can rebuild
            # plan_json for any future liquid_blocks that referenced the
            # old realpaths — without this, the dbid stays valid but
            # plan items would still point at the renamed-from path
            # and the player would hit ENOENT at airtime.
            scan_summary["post_scan"] = run_post_scan_cleanup(
                relinked=reconcile_summary.get("relinked") or [],
            )
            # If the cleanup function ITSELF accumulated errors,
            # mark the scan as not-fully-clean so callers can surface
            # a warning. Without this, a sub-failure (e.g. genre sweep
            # threw) was swallowed into post_scan.errors but the scan
            # summary's top-level success flags stayed clean.
            ps_errors = (scan_summary["post_scan"] or {}).get("errors") or []
            if ps_errors:
                scan_summary.setdefault("warnings", []).append(
                    f"post_scan cleanup raised {len(ps_errors)} error(s) — see post_scan.errors"
                )
                scan_summary["post_scan_ok"] = False
            else:
                scan_summary["post_scan_ok"] = True
        except Exception as e:  # noqa: BLE001
            _log.warning("Post-scan cleanup failed (non-fatal): %s", e)
            scan_summary["post_scan"] = {"errors": [str(e)]}
            scan_summary.setdefault("warnings", []).append(
                f"post_scan cleanup crashed: {e}"
            )
            scan_summary["post_scan_ok"] = False

        # New titles: their genres now, not at the agent's next tick.
        if scan_summary.get("added"):
            try:
                from krevon import genre_backfill_agent
                genre_backfill_agent.nudge()
            except Exception:  # noqa: BLE001
                pass

        # Drop the ShowCatalog process-level library cache so the next
        # _load_from_library call sees the fresh row set without
        # waiting for its (count, max_updated_at) probe to register
        # the change. Belt-and-suspenders — the probe would catch it
        # anyway, but explicit invalidation is cheaper than relying
        # on every caller to re-read.
        try:
            from krevon.catalog import ShowCatalog
            ShowCatalog.invalidate_library_cache()
        except Exception:
            pass

        # Mark the progress singleton complete so the polling clients
        # can flip to "done" state + show the final counts. Done in a
        # try/except so a publisher fault can't mask a successful scan.
        try:
            progress.finish_scan(summary={
                "total_entries": scan_summary.get("total_entries"),
                "added": scan_summary.get("added"),
                "updated": scan_summary.get("updated"),
                "skipped": scan_summary.get("skipped"),
                "orphans_deleted": scan_summary.get("orphans_deleted"),
                "settling": scan_summary.get("settling"),
                "scanned_categories": scan_summary.get("scanned_categories"),
            })
        except Exception:
            pass

        # Files skipped as still-copying get their own scan once they've
        # had time to settle — nobody should have to remember to scan
        # again (2026-09-30: a bumper saved a minute before a
        # manual scan was skipped, and Toon TV fell back to the global
        # bumper until the next hourly tick).
        if self._settling:
            _schedule_settle_followup(list(roots_to_scan.keys()),
                                      self._settle_seconds)

        return scan_summary

    # ------------------------------------------------------------------

    def _category_has_entries(self, category: str) -> bool:
        """Does the library already hold files for this category?"""
        from krevon.db_util import connect_db
        try:
            with connect_db(self.io.db_path) as conn:
                row = conn.execute(
                    "SELECT 1 FROM library_entries WHERE category = ? LIMIT 1",
                    (category,)).fetchone()
            return row is not None
        except Exception:  # noqa: BLE001
            return True      # can't tell → keep the warning

    def _scan_root(self, category: str, root: str) -> bool:
        """Walk one library root. Returns True if the root was actually
        walked, False if it was skipped (empty/missing/unmounted) — the
        caller MUST exclude skipped categories from orphan pruning, or a
        transient NFS outage during the hourly scan mass-deletes every
        row under the unreachable root (their last_seen_at never
        updates, so the unscoped prune sees the whole category as
        orphaned)."""
        if category not in _CATEGORY_TO_CONTENT_TYPE:
            self._unknown_categories.add(category)
            _log.warning(
                "library_roots category %r has no content_type mapping; "
                "defaulting to 'feature'. Add it to _CATEGORY_TO_CONTENT_TYPE "
                "in library_scanner.py if you want a different mapping.",
                category,
            )
        content_type = _CATEGORY_TO_CONTENT_TYPE.get(category, "feature")

        if not root:
            _log.warning("library_roots[%r] is empty — skipping", category)
            return False
        if not os.path.isdir(root):
            # A folder that has never held anything is "not set up yet"
            # (a fresh install has built-in default folders for every
            # category and logged a warning for each, every scan). A
            # folder whose files we already know about has gone missing
            # — a mount problem worth a warning.
            if self._category_has_entries(category):
                _log.warning("library_roots[%r] = %r doesn't exist or isn't a directory — skipping",
                             category, root)
            else:
                _log.info("library_roots[%r] = %r isn't there yet — nothing "
                          "to scan for that category", category, root)
                self.__dict__.setdefault("_never_set_up", set()).add(category)
            return False

        _log.info("Scanning library root %s (%s) → content_type=%s",
                  category, root, content_type)
        # Snapshot cumulative counters so the per-root "done" log line
        # below can report the DELTA for THIS root rather than the
        # cumulative-so-far totals. (Pre-fix the cumulative numbers
        # looked monotonically increasing across roots — e.g. the
        # cutover-night log "adult 9 / bumps 10 / commercials 273 /
        # ... / shows 8579" — which led readers to sum them and
        # produce a fake "13,973 indexed" total that didn't match
        # `library_entries` (8579 was the real total = cumulative at
        # the final root). See backlog/portal_api.md item #3.)
        _added_start = self._added
        _updated_start = self._updated
        _skipped_start = self._skipped
        _failed_start = len(self._failed)
        # Walk recursively. We need both the file path and the relative
        # path under the root to derive the tag from the immediate
        # subdirectory name.
        root_abs = os.path.abspath(root)
        # A folder that can't be listed (NFS stale handle / EIO, or one
        # renamed mid-walk) used to vanish silently: its files looked
        # deleted and the prune wiped their pins, segments, verdicts and
        # transcripts (review 2026-10-01). Any walk error makes this
        # root "not fully walked" — excluded from prune this scan.
        walk_errors: List[str] = []
        media_seen = 0
        for dirpath, dirnames, filenames in os.walk(
                root_abs, onerror=lambda e: walk_errors.append(
                    getattr(e, "filename", None) or str(e))):
            # Prune host-OS metadata + trash dirs in place. Mutating
            # `dirnames` during a top-down os.walk prevents the walker
            # from descending into them on subsequent iterations.
            #
            # Also defensive: if some prior process landed us already
            # inside one of these (shouldn't happen given the filter
            # above, but edge cases like symlinks could surprise us),
            # skip this dirpath entirely.
            dirnames[:] = [d for d in dirnames if d not in _IGNORED_DIR_NAMES]
            path_parts = set(dirpath.split(os.sep))
            if path_parts & _IGNORED_DIR_NAMES:
                continue

            rel = os.path.relpath(dirpath, root_abs)
            # rel "." means files at the root level (no subdir tag)
            if rel == ".":
                derived_tag = None
                bump_theme = None
            else:
                # Immediate subdirectory under the root becomes the tag.
                # For deeper paths (catalog/tv/Show/Season01/...), the
                # tag is still the show name (top component of rel).
                parts = rel.split(os.sep)
                derived_tag = parts[0]
                # For BUMPS only: capture the second-level subfolder
                # as bump_theme. So bumps/AfterHours/holiday/x.mp4
                # → derived_tag='AfterHours', bump_theme='holiday'.
                # bumps/AfterHours/x.mp4 → derived_tag='AfterHours',
                # bump_theme=None. Deeper levels are ignored (just
                # organizational). Other categories don't get a
                # bump_theme; column stays NULL.
                if category == "bumps" and len(parts) >= 2:
                    bump_theme = parts[1]
                else:
                    bump_theme = None

            # For games: the immediate subfolder is the system
            # (nes/snes/genesis/…). This becomes both the derived_tag
            # AND a dedicated `system` column for browse-by-platform.
            # Files at the games root level (no system subfolder) get
            # system=None — they'll show up under "Other" in the UI
            # but probably indicate a misorganized library; the user
            # can move them into a system folder and rescan.
            game_system = None
            if category == "games" and rel != ".":
                game_system = parts[0].lower()

            # Phase 1 of KREVON_GLOBAL_TAGS rollout (2026-05-09):
            # discover folder identity at the DIR level — once per
            # directory walk, before any per-file work. This means the
            # folder is registered in library_folders even if every
            # file under it hits the incremental fast-path (size+mtime
            # unchanged). The post-scan backfill_entry_folder_ids pass
            # then stamps folder_id on those fast-pathed entries
            # because the folder row now exists.
            #
            # Without this, the FIRST post-deploy scan (where every
            # file is unchanged) would create zero folder rows and
            # leave all entries with folder_id=NULL, defeating the
            # backfill. Per-dir cache hit avoids the round trip after
            # the first file in each unique folder.
            folder_id_for_dir: Optional[str] = None
            if derived_tag:
                root_abs_for_folder = os.path.abspath(root)
                # Realpath, as the entries' (see the category-root folder).
                folder_path = os.path.realpath(
                    os.path.join(root_abs_for_folder, derived_tag))
                cached = self._folder_id_cache.get(folder_path)
                if cached is not None:
                    folder_id_for_dir = cached
                else:
                    try:
                        folder_id_for_dir = self.io.upsert_folder(
                            current_path=folder_path,
                            derived_tag=derived_tag,
                        )
                        self._folder_id_cache[folder_path] = folder_id_for_dir
                    except Exception as e:  # noqa: BLE001
                        _log.warning(
                            "Phase1 upsert_folder (per-dir) failed for %s "
                            "(non-fatal): %s",
                            folder_path, e,
                        )
                        folder_id_for_dir = None

            for fname in filenames:
                file_path = os.path.join(dirpath, fname)
                ext = os.path.splitext(fname)[1].lower()
                media_type = self._media_type_for_ext(ext)
                if media_type is None:
                    continue  # not a media file we care about
                media_seen += 1
                # Krevon's own in-flight names (a renumber parks files as
                # ".renumber-PID-N.mkv") and macOS AppleDouble "._" files
                # are never episodes (review 2026-10-01).
                if fname.startswith((".renumber-", "._")):
                    continue
                # Skip transcode artifacts. ffmpeg / handbrake / plex etc.
                # often leave half-written files named e.g.
                # "The Golden Girls S01E07.tmp.mkv" behind. They match
                # the video-extension filter AND parse as valid episodes,
                # so the scanner used to index them as duplicates of the
                # real file. The scheduler then sometimes picked the
                # .tmp copy, leaving broken now-playing metadata on the
                # guide. (See backlog entry 2026-04-23: "Phantom
                # .tmp.* rows in the library.") Skip anything whose
                # basename contains a .tmp. segment before the real
                # extension.
                # Same class: the Convert tool writes its output as
                # "<base>.converted.<fmt>" IN the library tree
                # (transcode_worker._output_path_for). Swap mode renames
                # it onto the original, but non-swap jobs leave it as a
                # permanent sibling — and during an in-progress encode
                # the half-written file is there too. Indexing it makes
                # a schedulable duplicate row of the same content.
                if ".tmp." in fname.lower() or ".converted." in fname.lower():
                    _log.info(
                        "library_scanner: skipping transcode artifact %s",
                        file_path,
                    )
                    self._skipped += 1
                    continue
                self._index_file(file_path=file_path,
                                 root=root,
                                 derived_tag=derived_tag,
                                 bump_theme=bump_theme,
                                 content_type=content_type,
                                 media_type=media_type,
                                 category=category,
                                 game_system=game_system,
                                 folder_id=folder_id_for_dir)
                # Publish a tick to the progress singleton so polling
                # clients see live counts. Wrapped to never let a
                # publisher fault break the scan.
                try:
                    p = getattr(self, "_progress", None)
                    if p is not None:
                        p.file_indexed(category, file_path)
                except Exception:
                    pass

        # Per-root deltas (not cumulative). Total across all roots in
        # this scan is reported by the summary line in scan() and
        # ultimately matches `library_entries` row count.
        _log.info(
            "Library root %s done: added=%d updated=%d skipped=%d failed=%d "
            "(cumulative-so-far: added=%d updated=%d skipped=%d failed=%d)",
            category,
            self._added - _added_start,
            self._updated - _updated_start,
            self._skipped - _skipped_start,
            len(self._failed) - _failed_start,
            self._added, self._updated, self._skipped, len(self._failed),
        )
        if walk_errors:
            _log.warning(
                "Library root %s: %d folder(s) couldn't be listed (%s) — "
                "not pruning %s this scan", category, len(walk_errors),
                ", ".join(walk_errors[:3]), category)
            return False
        # An unmounted drive or share leaves its mount point behind as an
        # empty folder: it walks without error, and every row of the
        # category would then look deleted. No media at all under a root
        # the library has rows for is treated as unreachable.
        warn_key = (category, root_abs)
        if (media_seen == 0 and not getattr(self, "_force_prune", False)
                and self._category_has_entries(category)):
            self.__dict__.setdefault("_empty_roots", set()).add(category)
            if warn_key in _EMPTY_ROOT_WARNED:
                _log.info("library_roots[%r] = %r still holds no media files "
                          "— not pruning %s", category, root, category)
            else:
                _EMPTY_ROOT_WARNED.add(warn_key)
                _log.warning(
                    "library_roots[%r] = %r holds no media files but the "
                    "library has entries for %s — is the drive or share "
                    "mounted? Keeping its entries (not pruning %s)",
                    category, root, category, category)
            return False
        _EMPTY_ROOT_WARNED.discard(warn_key)
        return True

    # ------------------------------------------------------------------

    def _orphan_paths(self, scan_started_at, categories) -> List[str]:
        """Realpaths the orphan prune is about to delete (same rule as
        LibraryIO.delete_orphans[_in_categories])."""
        return [p for p, _c in self._orphan_rows(scan_started_at, categories)]

    def _orphan_rows(self, scan_started_at, categories) -> List[Tuple[str, str]]:
        """(realpath, category) of the rows the orphan prune is about to
        delete."""
        from krevon.db_util import connect_db
        sql = ("SELECT realpath, category FROM library_entries "
               "WHERE last_seen_at < ? "
               "AND id NOT IN (SELECT old_dbid FROM library_pending_reconcile "
               "WHERE resolution IS NULL)")
        args: list = [scan_started_at]
        if categories:
            sql += f" AND category IN ({','.join('?' * len(categories))})"
            args += list(categories)
        try:
            with connect_db(self.io.db_path) as conn:
                return [(r[0], r[1]) for r in conn.execute(sql, args)]
        except Exception as e:  # noqa: BLE001
            _log.info("orphan path lookup failed: %s", e)
            return []

    PRUNE_GUARD_MIN = 250      # rows — a deliberate folder removal is far less
    PRUNE_GUARD_SHARE = 0.03   # of the walked categories' rows

    def _prune_too_big(self, pruned: List[str], cats: List[str]) -> bool:
        """A scan that would prune a big slice of the library at once is
        far more likely a storage fault than real deletions: refuse and
        leave it to the operator (review 2026-10-01)."""
        if len(pruned) < self.PRUNE_GUARD_MIN:
            return False
        try:
            from krevon.db_util import connect_db
            with connect_db(self.io.db_path) as conn:
                total = conn.execute(
                    "SELECT COUNT(*) FROM library_entries WHERE category IN "
                    f"({','.join('?' * len(cats))})", cats).fetchone()[0]
        except Exception:  # noqa: BLE001
            total = 0
        if total and len(pruned) <= self.PRUNE_GUARD_SHARE * total:
            return False
        _log.warning(
            "Not pruning: %d of %d library rows in %s look deleted at once — "
            "more likely a storage problem than real deletions. Rows are "
            "kept; if the files really were removed, scan with "
            "force_prune=True.",
            len(pruned), total, ", ".join(cats))
        return True

    PRUNE_GUARD_CAT_MIN = 25     # rows a category must lose to be weighed
    PRUNE_GUARD_CAT_SHARE = 0.9  # of that category's rows

    def _categories_nearly_emptied(self, lost: Dict[str, int],
                                   cats: List[str]) -> List[str]:
        """Categories that would lose nearly all their rows in one prune.
        The whole-library guard misses them when the rest of the library
        is large; one category emptying at once is far more likely an
        unmounted drive than real deletions."""
        weighed = {c: n for c, n in lost.items()
                   if c in cats and n >= self.PRUNE_GUARD_CAT_MIN}
        if not weighed:
            return []
        try:
            from krevon.db_util import connect_db
            with connect_db(self.io.db_path) as conn:
                totals = dict(conn.execute(
                    "SELECT category, COUNT(*) FROM library_entries WHERE "
                    f"category IN ({','.join('?' * len(weighed))}) "
                    "GROUP BY category", list(weighed)).fetchall())
        except Exception:  # noqa: BLE001
            totals = {}
        emptied = []
        for c, n in sorted(weighed.items()):
            total = totals.get(c) or 0
            if total and n < self.PRUNE_GUARD_CAT_SHARE * total:
                continue
            emptied.append(c)
            _log.warning(
                "Not pruning %s: %d of its %d library rows look deleted at "
                "once — more likely a storage problem than real deletions. "
                "Rows are kept; if the files really were removed, scan with "
                "force_prune=True.", c, n, total)
        return emptied

    FORGET_BATCH = 200         # files per transaction in _forget_pruned

    def _forget_pruned(self, paths: List[str]) -> None:
        """Pruned files leave their sequences and per-file records, like
        a file removed through library_retire."""
        from krevon.db_util import connect_db
        from krevon.library_retire import forget_paths
        # Only a CONFIRMED "no such file": os.path.exists is also False
        # on EIO / ESTALE / EACCES, and forgetting wipes pins, segments,
        # verdicts, transcripts and chapter overrides.
        gone = [p for p in paths if _confirmed_gone(p)]
        if not gone:
            return
        try:
            # A batch per transaction: one transaction over thousands of
            # files (a whole library folder replaced) held the write lock
            # for minutes and every other part of the server failed with
            # "database is locked" meanwhile (2026-12-01, 18,000 files).
            n = 0
            for i in range(0, len(gone), self.FORGET_BATCH):
                batch = gone[i:i + self.FORGET_BATCH]
                with connect_db(self.io.db_path) as conn:
                    left = {r[0] for r in conn.execute(
                        "SELECT realpath FROM library_entries WHERE realpath IN "
                        f"({','.join('?' * len(batch))})", batch)}
                    batch = [p for p in batch if p not in left]
                    n += forget_paths(conn.cursor(), batch)
                    conn.commit()
            if n:
                _log.info("Removed %d deleted file(s) from %d sequence(s)",
                          len(gone), n)
        except Exception as e:  # noqa: BLE001
            _log.warning("Sequence cleanup after prune failed: %s", e)

    def _index_file(self, *, file_path: str, root: str,
                    derived_tag: Optional[str],
                    content_type: str, media_type: str,
                    category: Optional[str] = None,
                    bump_theme: Optional[str] = None,
                    game_system: Optional[str] = None,
                    folder_id: Optional[str] = None) -> None:
        try:
            realpath = os.path.realpath(file_path)
            # The path TVs ask for: media/<library folder>/<rest>, "/" on
            # every OS, wherever the folder is (media_path.to_library_path).
            player_path = to_library_path(file_path)

            # Still being written (an upload in progress): don't index it
            # yet — the next scan picks it up once it has settled. A row
            # that already exists (a file replaced in place) is marked
            # seen so orphan pruning doesn't drop it and its history.
            if media_type != "rom" and still_being_written(
                    file_path, self._settle_seconds):
                self._settling += 1
                try:
                    if self.io.get_size_mtime_by_realpath(realpath) is not None:
                        self.io.touch_last_seen(realpath)
                except Exception:  # noqa: BLE001
                    pass
                _log.info("Not yet: %s is still being written", file_path)
                return

            # A file already in the library whose SIZE changed was
            # replaced in place (or was imported mid-copy before the
            # settle guard): everything derived from the old bytes —
            # transcript, dialogue verdict, chapter/break timestamps,
            # segments — describes a file that's gone. Drop it so the
            # agents re-derive it. (A bare `touch` changes only mtime and
            # keeps all of it.)
            cached_prev = None
            try:
                cached_prev = self.io.get_size_mtime_by_realpath(realpath)
                if (cached_prev is not None and cached_prev[0] is not None
                        and cached_prev[0] != os.stat(file_path).st_size):
                    forget_derived_data(self.io.db_path, realpath)
            except Exception as e:  # noqa: BLE001
                _log.warning("Couldn't reset derived data for %s: %s",
                             file_path, e)

            # Incremental fast-path. Stat the file (one syscall, ~µs)
            # and compare against the cached size+mtime on the existing
            # row. If both match, the file hasn't changed since last
            # scan: skip the expensive ffprobe / NFO read / sidecar
            # poster lookup / ID3 extraction, and just touch
            # last_seen_at so orphan-pruning still treats it as live.
            #
            # Bypass when self._force_full is True (operator-requested
            # full rescan, or when sidecars/.nfo files were edited and
            # need re-read — caller passes force=True via the API).
            #
            # Behavioral note: this DOES mean sidecar updates (.nfo
            # text edits, replacing a poster.jpg) won't be picked up
            # automatically — only main-file changes trigger reprocess.
            # Operator workflows: (1) `touch` the video to bump mtime,
            # (2) hit Refresh with force=true on the library page, or
            # (3) use the per-show "Refresh from TMDB" button which
            # clears + re-enriches.
            if not getattr(self, "_force_full", False):
                try:
                    st = os.stat(file_path)
                    cached = cached_prev
                except (OSError, Exception):
                    st = None
                    cached = None
                if (
                    st is not None and cached is not None
                    and cached[0] is not None and cached[1] is not None
                    and cached[0] == st.st_size
                    # mtime can drift in the float epsilon over copy
                    # operations; sub-second tolerance is fine since
                    # genuine edits change mtime by at least seconds.
                    and abs(float(cached[1]) - float(st.st_mtime)) < 1.0
                ):
                    self.io.touch_last_seen(realpath)
                    self._unchanged += 1
                    return

            # Games are ROMs — not time-based media. Skip ffprobe
            # (it would either error or return junk on a binary blob)
            # and store duration=0. The libretro player engine doesn't
            # use this column for games.
            has_embedded_sub: Optional[int] = None
            if media_type == "rom":
                duration = 0.0
            else:
                if media_type == "video":
                    duration, has_embedded_sub = (
                        MediaProcessor.probe_duration_subs(file_path))
                else:
                    duration = MediaProcessor._get_duration(file_path)
                if duration is None or duration <= 0:
                    self._skipped += 1
                    _log.debug("Skip %s (no duration)", file_path)
                    # A probe that fails on a file already in the
                    # library (NFS hiccup, a rename mid-scan) must not
                    # get its row pruned with everything keyed to it.
                    try:
                        if self.io.get_size_mtime_by_realpath(
                                os.path.realpath(file_path)) is not None:
                            self.io.touch_last_seen(
                                os.path.realpath(file_path))
                    except Exception:  # noqa: BLE001
                        pass
                    return

            # PPV migration: capture full NFO + poster + TMDB
            # description / year so PPV's listing can render entirely
            # from library data without on-demand disk scanning.
            # Resolution priority (matches PPV's existing logic):
            #   - title:        NFO line 1 → TMDB cache title → cleaned basename
            #   - release_year: NFO line 2 → TMDB release_date[:4]
            #   - description:  NFO line 3 → TMDB overview
            #   - image_url:    sibling .jpg/.png → TMDB poster CDN URL
            meta = self._resolve_meta(file_path, content_type=content_type,
                                      category=category)

            # Music stations need first-class artist/album/track metadata
            # + embedded album art. Only run the audio extraction for
            # audio files under the music category — for other audio
            # (unusual but possible), skip since the overlay UI that
            # consumes this data is music-specific.
            music = {"artist": None, "album": None, "track_title": None,
                     "track_number": None, "image_url": None}
            if media_type == "audio" and category == "music":
                music = self._resolve_music_meta(file_path)
                # For music, the library_entries.title column stores the
                # track title (falling back to filename), not the
                # unresolved basename the generic resolver would pick.
                if music["track_title"]:
                    meta["title"] = music["track_title"]
                # Embedded art wins over meta["image_url"] for music
                # (the generic resolver would only find a sibling
                # poster, which is vanishingly rare next to an mp3).
                if music["image_url"]:
                    meta["image_url"] = music["image_url"]

            # Stat now (or reuse the stat from the fast-path check
            # above if we got that far). Worth one extra syscall for
            # the upsert path — gives us the cache values that let
            # subsequent scans skip this work.
            try:
                _st = os.stat(file_path)
                file_size_val = _st.st_size
                mtime_val = _st.st_mtime
            except OSError:
                file_size_val = None
                mtime_val = None

            # Phase 1 of KREVON_GLOBAL_TAGS rollout (2026-05-09):
            # folder_id was discovered at the dir level by _scan_root
            # (cached per-scan) and passed in as a kwarg. We just thread
            # it through to upsert_entry. Discovery at the dir level
            # ensures folder rows exist BEFORE the fast-path check, so
            # the post-scan backfill can stamp folder_id on entries
            # whose files were unchanged this scan.
            folder_id_val: Optional[str] = folder_id

            existed = self.io.get_entry_by_realpath(realpath) is not None
            self.io.upsert_entry(
                realpath=realpath,
                path=player_path,
                title=meta["title"],
                duration=float(duration),
                derived_tag=derived_tag,
                content_type=content_type,
                media_type=media_type,
                hints=None,  # M2 will preserve hints from filename markers
                category=category,
                description=meta["description"],
                release_year=meta["release_year"],
                image_url=meta["image_url"],
                movie_backdrop_path=meta.get("movie_backdrop_path"),
                bump_theme=bump_theme,
                artist=music["artist"],
                album=music["album"],
                track_title=music["track_title"],
                track_number=music["track_number"],
                system=game_system,
                file_size=file_size_val,
                mtime=mtime_val,
                has_embedded_sub=has_embedded_sub,
                folder_id=folder_id_val,
            )
            if existed:
                self._updated += 1
            else:
                self._added += 1
            # Content fingerprint (partial_hash) — opportunistic compute
            # when the toggle is on. New INSERT gets one immediately.
            # Existing rows with NULL partial_hash also get one (fills
            # the column over time without a separate backfill pass).
            if self._partial_hash_enabled and file_size_val is not None:
                try:
                    existing = self.io.get_entry_by_realpath(realpath) or {}
                    if not existing.get("partial_hash"):
                        from krevon.library_io import compute_partial_hash
                        ph = compute_partial_hash(realpath)
                        if ph:
                            self.io.set_partial_hash(realpath, ph)
                except Exception:
                    pass
            # NOTE: library-derived tags (Golden Girls, 80s, nes, etc.)
            # are NOT mirrored into the programming-overlay `tags`
            # table. That table is reserved for user-defined override
            # tags — content pools the admin manually composes for
            # thematic scheduling (e.g. "scifi_movies", "westerns").
            # The schedule editor's tag picker reads its options from
            # the catalog/library_entries directly via /catalogs/
            # {network}, so library-derived tags surface there
            # without polluting the Overrides admin page.
        except Exception as e:  # noqa: BLE001
            self._failed.append((file_path, str(e)))
            _log.warning("Library scan failed on %s: %s", file_path, e)

    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Music metadata + album art extraction
    # ------------------------------------------------------------------
    def _resolve_music_meta(self, file_path: str) -> Dict[str, Any]:
        """Pull artist / album / track_title / track_number and embedded
        album art out of an audio file. Falls back to path-derived
        defaults when tags are missing or mutagen can't read the file.

        Album art is extracted once per unique (album, artist) pair and
        cached in runtime/music_art/<sha1-of-realpath>.jpg. The returned
        image_url is the master-relative path the overlay will fetch.
        """
        out: Dict[str, Any] = {
            "artist": None, "album": None, "track_title": None,
            "track_number": None, "image_url": None,
        }
        try:
            import mutagen  # type: ignore
        except Exception:
            return out

        try:
            audio = mutagen.File(file_path)
        except Exception as e:  # noqa: BLE001
            _log.debug("mutagen failed to open %s: %s", file_path, e)
            return out
        if audio is None:
            return out

        # Text tags — mutagen normalizes keys across ID3v2 / MP4 / Vorbis
        # via .tags, but the key names differ. Try common spellings for
        # each field.
        tag_mappings = {
            "artist":     ["TPE1", "artist", "\xa9ART", "ARTIST"],
            "album":      ["TALB", "album",  "\xa9alb", "ALBUM"],
            "track_title":["TIT2", "title",  "\xa9nam", "TITLE"],
        }
        def _read(keys):
            tags = getattr(audio, "tags", None) or {}
            for k in keys:
                v = tags.get(k)
                if v is None:
                    continue
                if isinstance(v, list) and v:
                    v = v[0]
                s = str(v).strip()
                if s:
                    return s
            return None
        for field, keys in tag_mappings.items():
            out[field] = _read(keys)

        # Track number: TRCK like "3/12" or MP4 "trkn" tuple [(3,12)]
        try:
            tags = getattr(audio, "tags", None) or {}
            for k in ("TRCK", "tracknumber", "TRACKNUMBER"):
                v = tags.get(k)
                if v is None:
                    continue
                if isinstance(v, list) and v:
                    v = v[0]
                s = str(v).split("/")[0].strip()
                if s.isdigit():
                    out["track_number"] = int(s)
                    break
            if out["track_number"] is None:
                v = tags.get("trkn")
                if v and isinstance(v, list) and v:
                    first = v[0]
                    if isinstance(first, tuple) and first:
                        out["track_number"] = int(first[0])
        except Exception:
            pass

        # Filename fallback — many rips have NO track tag but name
        # files "01 - Title.mp3" / "01_Title.mp3" / "1. Title.mp3".
        # Parse a leading 1–3 digit number followed by a separator
        # (the separator requirement excludes 4-digit years like
        # "1984 - Song"). The Birthday Massacre / Pins and Needles
        # case, 2026-05-17.
        if out["track_number"] is None:
            import re as _re
            stem = os.path.splitext(os.path.basename(file_path))[0]
            m = _re.match(r"\s*0*(\d{1,3})\s*[-._)\]]+\s*", stem)
            if m:
                try:
                    out["track_number"] = int(m.group(1))
                except ValueError:
                    pass

        # Embedded album art. ID3: APIC frames; MP4: covr; FLAC: .pictures;
        # Vorbis: METADATA_BLOCK_PICTURE base64. We try the easy paths
        # and bail silently if none match — the overlay tolerates a
        # missing image_url.
        art_bytes = None
        art_ext = ".jpg"
        try:
            tags = getattr(audio, "tags", None)
            # ID3 (mp3): APIC:<description> keys
            if tags is not None and hasattr(tags, "getall"):
                # ID3 stores APIC under description-suffixed keys
                # ("APIC:Album cover"), so `"APIC" in tags` is False
                # and the old guard skipped getall entirely — every
                # MP3 with embedded art was missed. getall("APIC")
                # already returns [] when there are none.
                frames = tags.getall("APIC")
                if frames:
                    art_bytes = frames[0].data
                    mime = (frames[0].mime or "").lower()
                    art_ext = ".png" if "png" in mime else ".jpg"
            # MP4 / M4A: covr tag is a list of MP4Cover
            if not art_bytes and tags is not None:
                covr = None
                try:
                    covr = tags.get("covr")
                except Exception:
                    covr = None
                if covr and isinstance(covr, list) and covr:
                    art_bytes = bytes(covr[0])
                    # MP4Cover.imageformat: 13=jpeg, 14=png
                    fmt = getattr(covr[0], "imageformat", None)
                    art_ext = ".png" if fmt == 14 else ".jpg"
            # FLAC
            if not art_bytes:
                pics = getattr(audio, "pictures", None)
                if pics:
                    art_bytes = pics[0].data
                    mime = (pics[0].mime or "").lower()
                    art_ext = ".png" if "png" in mime else ".jpg"
            # OGG Vorbis / OggOpus: METADATA_BLOCK_PICTURE tag holds a
            # base64-encoded FLAC Picture block. Decode + parse out the
            # image bytes. mutagen has a helper for this (Picture.from_base64),
            # but it isn't exposed on every version — fall back to
            # manual parse if needed.
            if not art_bytes and tags is not None:
                try:
                    raw = tags.get("metadata_block_picture") or tags.get("METADATA_BLOCK_PICTURE")
                    if raw:
                        if isinstance(raw, list) and raw:
                            raw = raw[0]
                        import base64
                        try:
                            from mutagen.flac import Picture as _FlacPicture
                            pic = _FlacPicture(base64.b64decode(raw))
                            art_bytes = pic.data
                            mime = (pic.mime or "").lower()
                            art_ext = ".png" if "png" in mime else ".jpg"
                        except Exception:
                            pass
                except Exception:
                    pass
        except Exception as e:  # noqa: BLE001
            _log.debug("album art extraction failed for %s: %s", file_path, e)

        # Sibling fallback — cover.jpg / folder.jpg / AlbumArt.jpg next
        # to the audio file. Lots of libraries dump art this way.
        if not art_bytes:
            dirn = os.path.dirname(file_path)
            for name in ("cover.jpg", "cover.png", "folder.jpg", "folder.png",
                         "AlbumArt.jpg", "albumart.jpg", "album.jpg"):
                p = os.path.join(dirn, name)
                if os.path.exists(p):
                    try:
                        with open(p, "rb") as f:
                            art_bytes = f.read()
                        art_ext = os.path.splitext(name)[1].lower()
                        break
                    except Exception:
                        pass

        if art_bytes:
            try:
                import hashlib
                h = hashlib.sha1(os.path.realpath(file_path).encode("utf-8")).hexdigest()
                art_dir = os.path.join("runtime", "music_art")
                os.makedirs(art_dir, exist_ok=True)
                art_path = os.path.join(art_dir, f"{h}{art_ext}")
                if not os.path.exists(art_path) or os.path.getsize(art_path) != len(art_bytes):
                    with open(art_path, "wb") as f:
                        f.write(art_bytes)
                out["image_url"] = f"/runtime/music_art/{h}{art_ext}"
            except Exception as e:  # noqa: BLE001
                _log.warning("could not write album art for %s: %s", file_path, e)

        # Path fallbacks when ID3 tags are missing. Convention:
        # <root>/<category-tag>/<Artist>/<Album>/<track>.mp3
        # The per-level split lets us recover artist + album from
        # the folder structure even on tag-less files.
        if out["artist"] is None or out["album"] is None or out["track_title"] is None:
            parts = os.path.normpath(file_path).split(os.sep)
            # work back from the filename
            if out["track_title"] is None:
                base = os.path.splitext(parts[-1])[0]
                # Strip a leading track number ("01 " / "01-") for cleanliness
                import re as _re
                base = _re.sub(r"^\d+\s*[-._ ]?\s*", "", base).strip()
                out["track_title"] = base or os.path.splitext(parts[-1])[0]
            if out["album"] is None and len(parts) >= 2:
                out["album"] = parts[-2]
            if out["artist"] is None and len(parts) >= 3:
                out["artist"] = parts[-3]

        return out

    def _resolve_title(self, file_path: str) -> str:
        """Lazy import + resilient title resolution.

        title_resolver is in krevon/programming/ which depends on bits
        the scanner doesn't otherwise touch — keep the import inline
        so a problem there doesn't break library scans.
        """
        try:
            from krevon.programming.title_resolver import resolve_title
            return resolve_title(file_path)
        except Exception as e:  # noqa: BLE001
            _log.debug("title_resolver failed for %s (%s); using basename",
                       file_path, e)
            return os.path.splitext(os.path.basename(file_path))[0]

    def _resolve_meta(self, file_path: str, *,
                      content_type: str = "feature",
                      category: Optional[str] = None) -> Dict[str, Any]:
        """Resolve title + description + release_year + image_url for
        a library entry, the same way PPV's movie list resolves a
        movie from a folder, so the library captures the data PPV
        would otherwise rebuild on every request.

        Resolution order per field:
          - NFO sibling file (line 1=title, line 2=info/year, line 3=description)
          - TMDB cache (when no NFO; never makes a network call —
            fills only what the cache already has)
          - For title: cleaned basename as last resort
          - For poster: sibling .jpg/.png → /ppv/image/... URL when local;
            TMDB poster CDN URL otherwise; None if neither

        Local poster URL uses /ppv/image/{channel}/{file} shape so it
        matches what PPV already serves. We don't have the channel
        number at scan time, but the URL structure is `/ppv/image/0/`
        is invalid for live use — instead we store None for image_url
        when only a local poster exists, and the PPV listing endpoint
        can re-derive the channel-prefixed URL from the realpath at
        request time. TMDB CDN URLs ARE stored verbatim (they're
        absolute and channel-independent).
        """
        out: Dict[str, Any] = {
            "title": None, "description": None,
            "release_year": None, "image_url": None,
            "movie_backdrop_path": None,
        }
        base, _ext = os.path.splitext(file_path)
        base_name = os.path.basename(base)

        # 1) NFO sibling (the user-curated source of truth)
        nfo_path = base + ".nfo"
        nfo_data = None
        if os.path.exists(nfo_path):
            try:
                with open(nfo_path, "r", encoding="utf-8") as f:
                    lines = [ln.strip() for ln in f.readlines()]
                if lines and lines[0].startswith("<"):
                    # XML (Kodi-style) .nfo — not the three-line PPV
                    # format. Episode details are applied by the enrich
                    # post-pass (krevon/episode_nfo.py); a <movie> file
                    # maps onto the same three fields here.
                    nfo_data = None
                    import xml.etree.ElementTree as _ET
                    _root = _ET.parse(nfo_path).getroot()
                    if _root.tag == "movie":
                        def _t(tag):
                            el = _root.find(tag)
                            return (el.text or "").strip() if el is not None else ""
                        nfo_data = {"title": _t("title"),
                                    "info": _t("year"),
                                    "description": _t("plot")}
                    lines = []
                if lines:
                    nfo_data = {
                    "title": lines[0] if len(lines) > 0 else "",
                    "info":  lines[1] if len(lines) > 1 else "",
                    "description": lines[2] if len(lines) > 2 else "",
                }
            except Exception as e:  # noqa: BLE001
                _log.debug("NFO read failed for %s: %s", nfo_path, e)
        if nfo_data:
            out["title"] = nfo_data["title"] or None
            out["release_year"] = nfo_data["info"] or None
            out["description"] = nfo_data["description"] or None

        # 2) Local poster sibling
        local_poster = None
        for ext in (".jpg", ".jpeg", ".png"):
            p = base + ext
            if os.path.exists(p):
                local_poster = p
                break
        # See docstring: image_url stays None when only a local
        # poster exists; PPV endpoint re-derives the /ppv/image/...
        # URL at request time (channel number isn't known here).

        # 2b) Local backdrop sibling (16:9 landscape companion to the
        # portrait poster). When the user has uploaded a custom backdrop
        # via the library editor it lives at `{base}.backdrop.{ext}` and
        # we point movie_backdrop_path at the /library/backdrop serve
        # URL. This always beats whatever TMDB has cached.
        for ext in (".jpg", ".jpeg", ".png"):
            p = base + ".backdrop" + ext
            if os.path.exists(p):
                from urllib.parse import quote as _q
                out["movie_backdrop_path"] = f"/library/backdrop?realpath={_q(file_path, safe='')}"
                break

        # 3) TMDB cache fallback for any field still empty.
        # First pass reads what the cache already has — no network. If
        # the cache miss leaves us bare AND the row is eligible for a
        # live fetch (movie / special, no NFO, budget remaining), step
        # 3b makes one bounded TMDB call which warms the cache, then we
        # re-read it. The single re-read keeps the lookup-and-merge
        # logic in one place.
        helper = None
        cache_path = None
        try:
            from krevon.server.api.tmdb_helper import get_tmdb_helper
            helper = get_tmdb_helper()
            if helper and helper.is_configured():
                cache_path = helper._get_cache_path(base_name)
        except Exception as e:  # noqa: BLE001
            _log.debug("TMDB helper init failed for %s: %s", file_path, e)
            helper = None
            cache_path = None

        def _merge_from_cache():
            if not cache_path or not cache_path.exists():
                return
            try:
                import json as _json
                with open(cache_path, "r", encoding="utf-8") as f:
                    tmdb = _json.load(f)
            except Exception as e:  # noqa: BLE001
                _log.debug("TMDB cache read failed for %s: %s", file_path, e)
                return
            if not out["title"]:
                out["title"] = tmdb.get("title")
            if not out["release_year"]:
                rd = tmdb.get("release_date") or ""
                out["release_year"] = rd[:4] if rd else None
            if not out["description"]:
                out["description"] = tmdb.get("overview") or None
            if not out["image_url"] and not local_poster:
                out["image_url"] = tmdb.get("poster_url")
            # 16:9 landscape backdrop for the on-TV guide top panel
            # (and anywhere else that wants a hero image instead of
            # the portrait poster). Fall back to the poster URL as a
            # last resort when TMDB has no backdrop, so consumers
            # always have *something* to render.
            if not out.get("movie_backdrop_path"):
                bp = tmdb.get("backdrop_path")
                if bp:
                    from krevon.server.api.tmdb_helper import TMDB_IMAGE_BASE_URL
                    out["movie_backdrop_path"] = f"{TMDB_IMAGE_BASE_URL}{bp}"

        _merge_from_cache()

        # 3b) Bounded live TMDB fetch.
        # Triggers when:
        #   - tmdb helper is configured
        #   - row is movie / special category (TV uses a separate
        #     enrichment pass via library_enrich.py)
        #   - no NFO sibling (NFO is the user's source of truth — never
        #     override)
        #   - description is still missing after cache merge (the
        #     "is this row enriched?" sentinel — title alone could come
        #     from basename cleanup)
        #   - per-scan budget remaining
        # Each successful fetch warms the local cache file, so the
        # very next merge reads the result and the row is enriched
        # before upsert. Misses are still budget-charged so a
        # filename TMDB has never heard of doesn't burn unbounded
        # retries every hour.
        eligible_for_live = (
            self._live_tmdb_enabled
            and helper is not None
            and (category in _LIVE_TMDB_CATEGORIES)
            and (not nfo_data)
            and (not out["description"])
        )
        if eligible_for_live:
            if self._live_tmdb_budget <= 0:
                self._live_tmdb_deferred += 1
                _log.debug(
                    "Live TMDB deferred (budget exhausted) for %s", file_path,
                )
            else:
                self._live_tmdb_attempted += 1
                self._live_tmdb_budget -= 1
                try:
                    fetched = helper.search_movie(base_name)
                except Exception as e:  # noqa: BLE001
                    fetched = None
                    _log.debug("Live TMDB fetch raised for %s: %s",
                               file_path, e)
                if fetched:
                    self._live_tmdb_hit += 1
                    _merge_from_cache()
                else:
                    self._live_tmdb_miss += 1

        # 4) Title last-resort: cleaned basename via title_resolver
        if not out["title"]:
            out["title"] = self._resolve_title(file_path)

        return out

    @staticmethod
    def _media_type_for_ext(ext: str) -> Optional[str]:
        if ext in _VIDEO_EXTENSIONS:
            return "video"
        if ext in _AUDIO_EXTENSIONS:
            return "audio"
        if ext in _ROM_EXTENSIONS:
            return "rom"
        return None

    # ------------------------------------------------------------------

    def _summary(self, scan_started_at: datetime,
                 orphans_deleted: int,
                 scanned_categories: Optional[List[str]] = None) -> Dict[str, object]:
        # scan_started_at is UTC (see scan() comment); convert back
        # to local for human-readable display in the API summary so
        # users don't have to mentally TZ-convert.
        started_local = scan_started_at.replace(tzinfo=timezone.utc).astimezone()
        return {
            "started_at": started_local.replace(tzinfo=None).isoformat(timespec="seconds"),
            # UTC space-separated form retained for callers that want
            # to lex-compare against library_entries.created_at (which
            # SQLite stores as space-separated UTC via CURRENT_TIMESTAMP,
            # e.g. '2026-05-04 23:50:00'). isoformat()'s default 'T'
            # separator would compare wrong because ' ' < 'T' in ASCII.
            # The local `started_at` above is for human display only.
            "scan_started_at_utc": scan_started_at.strftime("%Y-%m-%d %H:%M:%S"),
            "completed_at": datetime.now().isoformat(timespec="seconds"),
            "library_roots": self.library_roots,
            "scanned_categories": scanned_categories or list(self.library_roots.keys()),
            "added": self._added,
            "updated": self._updated,
            "skipped": self._skipped,
            "unchanged": self._unchanged,
            "settling": self._settling,
            "failed": [{"path": p, "error": e} for p, e in self._failed],
            "orphans_deleted": orphans_deleted,
            "total_entries": self.io.count_entries(),
            "unknown_categories": sorted(self._unknown_categories),
            "live_tmdb": {
                "enabled": self._live_tmdb_enabled,
                "budget_initial": self._live_tmdb_initial_budget,
                "budget_remaining": self._live_tmdb_budget,
                "attempted": self._live_tmdb_attempted,
                "hit": self._live_tmdb_hit,
                "miss": self._live_tmdb_miss,
                "deferred": self._live_tmdb_deferred,
            },
        }
