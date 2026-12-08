"""A station's catalog: everything it can air, indexed by tag, and the
picks that fill its programmes and breaks.

Library stations (uses_library) load their index from library_entries.
Other stations scan their own folders into catalog_entries
(build_catalog) and load that back. Either way the picks below work on
the same index: clip_index (tag -> entries) and tag_index (global tag
UUID -> entries).

Picks are random among the least-played candidates, so the number and
order of random draws is part of what makes a schedule; existing
schedules are never regenerated, but new ones must keep coming out the
way they always have for the same library and seed."""
import logging
import os.path
import random
from pathlib import Path
from typing import Any, Dict, List

from krevon.catalog_entry import CatalogEntry, MatchingContentNotFound, NoFillerContentFound
from krevon.catalog_api import CatalogAPI
from krevon.station_manager import StationManager
from krevon.timings import MIN_5, DAYS
from krevon.liquid_blocks import ReelBlock
from krevon.media_processor import MediaProcessor
from krevon.sequence_api import SequenceAPI

# The shown names of the two bump positions; also the suffix of their
# buckets in clip_index ("<bump folder>-prebump").
_PRE = "prebump"
_POST = "postbump"

# Index keys that are not programmes.
_NOT_PROGRAMMES = ("sign_off", "off_air")


def _clip_seconds(path):
    """Length of a sign-off / off-air video: the container's length to the
    hundredth of a second, read with the image's own ffprobe (the value
    these clips have always been measured with)."""
    return MediaProcessor.read_clip_duration(path)


def _fitting(entries, seconds, when):
    """The entries shorter than `seconds`, at least a second long
    (zero-length files are broken) and allowed at `when` by their folder
    hints, in their order. Runs for every pick, so it stays one loop."""
    allowed = MediaProcessor._test_candidate_hints
    return [e for e in entries
            if e.duration < seconds and e.duration >= 1 and allowed(e.hints, when)]


_NEXT_UP_KEYS: dict = {}


def _next_up_keys(lookahead):
    """The next/ folder buckets that announce what follows: first the
    ones without the current show ("--B", "--B--C", "--B--C--D"), then
    the ones that start from it ("A--B", ...). A chain stops at the
    first empty name. Asked for on every bump pick, so remembered."""
    try:
        key = tuple(lookahead[:4])
        known = _NEXT_UP_KEYS.get(key)
    except TypeError:       # a name that cannot be a dict key
        return _spell_next_up_keys(lookahead)
    if known is None:
        if len(_NEXT_UP_KEYS) > 4096:
            _NEXT_UP_KEYS.clear()
        known = _NEXT_UP_KEYS[key] = tuple(_spell_next_up_keys(lookahead))
    return known


def _spell_next_up_keys(lookahead):
    current = lookahead[0] if len(lookahead) > 0 else None
    following = []
    for name in lookahead[1:4]:
        if not name:
            break
        following.append(name)
    if not following:
        return []
    chains = ["--".join(following[:n]) for n in range(1, len(following) + 1)]
    keys = [f"next/--{c}" for c in chains]
    if current:
        keys += [f"next/{current}--{c}" for c in chains]
    return keys


class ShowCatalog:
    prebump = _PRE
    postbump = _POST
    # (station, bump_dir) pairs already warned about in this process.
    _bump_dir_warned: set = set()

    def __init__(self, config, rebuild_catalog=False, load=True, debug=False, force=False, skip_chapter_scan=False):
        self.config = config
        self._l = logging.getLogger(f"{config['network_name']} - CAT")
        self.clip_index = {}
        # Keys of clip_index after a folder build (empty after a load).
        self.tags = []
        # Global tag UUID -> the entries it stands for. Built by
        # _load_from_library; find_candidate looks here first, so a day
        # block naming a tag by UUID gets its members, while bumps,
        # commercials and plain folder tags stay in clip_index.
        self.tag_index = {}
        # library_entries.uuid -> CatalogEntry, filled while loading the
        # library so tag_index needs no second query.
        self._entry_by_uuid_cache = {}
        self._fluid = None
        self.min_gap = 3
        self.skip_chapter_scan = skip_chapter_scan
        if rebuild_catalog:
            if force:
                self._l.info("Rebuilding catalog with force flag - will delete existing catalog")
                CatalogAPI.delete_catalog(config)
            self.build_catalog()
        elif load:
            self.load_catalog()

    def _write_catalog(self):
        """Save a folder build: every entry of every bucket, enriched
        with TMDB data and manual corrections, upserted so existing rows
        keep their ids and play counts."""
        entries = []
        for tag, bucket in self.clip_index.items():
            try:
                for item in bucket:
                    if isinstance(item, CatalogEntry):
                        entries.append(item)
                    else:
                        self._l.warning("Entry %r on tag %r is not a CatalogEntry instance. Skipping.", item, tag)
            except Exception as e:  # a bucket that is a single entry (off_air_image)
                self._l.error("Error processing tag %r: %s", tag, e)

        # Never raises: an enrichment failure is logged and the write
        # goes on with whatever was filled in.
        self._enrich_with_tmdb(entries)

        CatalogAPI.upsert_catalog(self.config, entries)
        # The rebuild only adds and refreshes: the rows of files that are
        # gone since are removed here (2026-12-07).
        try:
            from krevon.catalog_prune import prune_gone
            prune_gone(StationManager().server_conf["db_path"], self.config["network_name"])
        except Exception as e:  # noqa: BLE001 — the build itself is done
            self._l.info("catalog prune skipped: %s", e)

    def _enrich_with_tmdb(self, entries):
        """Apply TMDB episode metadata + manual overrides to feature
        entries in place.

        Two passes:
          1. TMDB enrichment (opt-in via tmdb_api_key). Uses the disk
             cache from runtime/tmdb_cache/ so rebuilds are fast.
          2. Manual override application from catalog_metadata_overrides.
             Always runs regardless of TMDB settings because overrides
             are the source of truth for user corrections and survive
             catalog rebuilds independent of TMDB.

        Opt-in via confs/main_config.json:
          tmdb_api_key  -> TMDB v3 API key (required for pass 1)
          tmdb_enabled  -> bool, default true. Set false to skip pass 1
                           even when the key is present.
        """
        # Pass 2 (manual overrides) runs unconditionally - user
        # corrections shouldn't be gated on whether TMDB is configured.
        enricher = None

        try:
            from krevon.metadata.tmdb_client import make_tmdb_client_from_server_conf
            from krevon.metadata.enricher import CatalogEnricher
        except Exception as e:
            # warning, not debug — these modules ship with master, so
            # an import failure means a real packaging / install issue
            # the operator should see surfaced.
            self._l.warning("TMDB metadata modules unavailable (%s), skipping enrichment", e)
            return

        try:
            server_conf = StationManager().server_conf
        except Exception as e:
            self._l.warning("Cannot read server_conf for TMDB enrichment (%s)", e)
            return

        # Pass 1: TMDB enrichment
        tmdb_wanted = (
            server_conf.get("tmdb_enabled") is not False
            and bool(server_conf.get("tmdb_api_key"))
        )
        if tmdb_wanted:
            try:
                show_overrides = {}
                try:
                    show_overrides = CatalogAPI.get_all_show_tmdb_overrides()
                except Exception as oe:
                    self._l.warning("Could not load show TMDB overrides: %s", oe)
                client = make_tmdb_client_from_server_conf(server_conf)
                enricher = CatalogEnricher(client, show_overrides=show_overrides)
                if enricher.enabled():
                    self._l.info("Running TMDB metadata enrichment on feature content...")
                    enricher.enrich_entries(entries)
                    enricher.log_summary()
            except Exception as e:
                self._l.warning("TMDB enrichment aborted mid-run: %s", e)

        # Pass 2: manual overrides (always runs). Overrides are keyed
        # by realpath and shared across all stations - one edit applies
        # everywhere the same physical file is referenced.
        try:
            overrides = CatalogAPI.get_all_overrides()
            if overrides:
                if enricher is None:
                    # Need an enricher instance for apply_overrides but
                    # didn't make one in pass 1 (TMDB disabled). Construct
                    # a no-op client just so we can use the method.
                    from krevon.metadata.tmdb_client import TMDBClient
                    enricher = CatalogEnricher(TMDBClient(api_key=None))
                enricher.apply_overrides(entries, overrides)
        except Exception as e:
            self._l.warning("Manual override application aborted mid-run: %s", e)


    def load_catalog(self):
        if self.config["network_type"] == "streaming":
            return

        # Programming Overlay v1.5: when a station has uses_library=true
        # we pull its clip_index from the universal library_entries
        # table (joined with this station's station_rotation row for
        # per-station play counts) instead of from the per-station
        # catalog_entries. Same CatalogEntry-shaped objects, same
        # find_candidate / find_bump downstream — only the data source
        # differs. Non-library stations stay on the
        # per-station catalog_entries flow.
        if self.config.get("uses_library"):
            self._load_from_library()
            return

        # Rows come sorted by tag then title; each tag's bucket keeps
        # that order (it decides which of equally-played files a pick
        # can land on).
        index = {}
        for entry in CatalogAPI.get_entries(self.config):
            index.setdefault(entry.tag, []).append(entry)
        self.clip_index = index

    def _load_from_library(self):
        """Build clip_index from library_entries + station_rotation.

        Loads library content into the same shape `find_candidate`
        and `find_bump` already expect:

          - Features: indexed by their derived_tag (e.g. clip_index
            ['Golden_Girls'] = [episodes...]). Slot configs that
            reference 'tags: Golden_Girls' continue to work because
            library scanner sets derived_tag from the immediate-
            subdir name during scan, mirroring the per-station
            catalog scanner's behavior.

          - Commercials: indexed under the station's commercial_dir
            value (defaults to 'commercials'). All library entries
            with content_type='commercial' land here regardless of
            which subdir they came from.

          - Bumps: indexed under the station's bump_dir value
            (default 'bumps'). All library entries with
            content_type='bump'.

        Per-station play counts come from station_rotation. Library
        entries with no rotation row default to count=0 (never aired
        on this station).

        Performance: with N uses_library stations and M library rows,
        a naive implementation does N×M loads on every reload (every
        station instance re-fetches the whole library). We cache the
        full library row list at the class level keyed by (count,
        max_updated_at) so all stations within one reload pass share
        a single SELECT against library_entries. Cache invalidates
        automatically when the library changes (scan adds/removes
        rows, or any UPDATE bumps updated_at).
        """
        from krevon.library_io import LibraryIO

        station_name = self.config["network_name"]
        io = LibraryIO()
        rotation = io.get_rotation(station_name)  # realpath -> {play_count, last_played_at}

        # Group bucket keys: features by derived_tag; commercials and
        # bumps under the station-config-named bucket so existing
        # find_bump (which looks up clip_index[self.config['bump_dir']])
        # still finds them.
        commercial_bucket = self.config.get("commercial_dir") or "commercials"
        bump_bucket = self.config.get("bump_dir") or "bumps"

        # Commercial pool gating (introduced 2026-04-23). When the
        # station config sets `commercial_pools` to a non-empty list,
        # only library_entries whose derived_tag (= immediate sub-
        # directory under library_roots.commercials) is in that list
        # are included. Entries with NULL/empty derived_tag (root-
        # level files in the commercials directory) are always
        # included — they're the implicit "default" pool every
        # station gets. Missing key or empty list = no filtering
        # (back-compat: every station gets every commercial).
        raw_pools = self.config.get("commercial_pools")
        commercial_pools_set = set(raw_pools) if raw_pools else None
        # Opt-out of the root-level "default" commercial pool. Default
        # behavior (flag absent or False): root-level files in the
        # commercials directory are always included for every station,
        # matching the long-standing implicit "default pool" contract.
        # When the operator unchecks the Default row in the station
        # editor (only allowed when the station has at least one
        # subfolder pool selected) this flips True and root entries
        # are skipped here. Pool Calendar injection (find_commercial)
        # never injects root content, so it's not affected.
        exclude_default = bool(self.config.get("commercial_pools_exclude_default"))

        self.clip_index = {}
        # Pool Calendar (introduced 2026-04-23) needs to reach every
        # commercial pool at picker time, not just the station's
        # selection — a calendar rule may inject "holidays" into a
        # station that only opted into "80s". Build a parallel index
        # keyed by derived_tag holding ALL commercial entries, used
        # by find_commercial when active rules add extra pools.
        # NOTE: also includes root-level (NULL tag) entries under the
        # special key "" so callers can union them in if needed (but
        # they're always-on, so already in the regular bucket).
        self.commercial_pool_index = {}

        # Per-catalog Pool Calendar lookup cache (added 2026-05-09 for
        # schedule-gen perf). Active rules depend only on the date —
        # is_active_at filters by date_range or annual MM-DD, never by
        # HH:MM — so the same date returns the same set of pools/themes
        # regardless of slot time. The catalog is built once per
        # generate_range_v2 pass, so the cache is naturally scoped to a
        # single generation and invalidates by re-creation. Each entry
        # collapses ~5-10 PoolCalendarIO DB hits per slot into one per
        # day for a month-gen — measured 18s of plan-build savings on
        # Crime TV.
        self._pc_pools_cache: dict = {}      # date_iso → set[str]
        self._pc_share_cache: dict = {}      # date_iso → int | None
        # Holiday share bookkeeping for this generation pass: ad slots
        # decided while a holiday rule was active, and how many went to it.
        self._hol_slots = 0
        self._hol_picks = 0
        self._pc_bumps_cache: dict = {}      # date_iso → list[dict]

        # Bump theming (2026-04-23): when bumps live in a per-station
        # subfolder (bumps/{StationName}/...), this catalog uses ONLY
        # that station's bumps + any active Pool Calendar bump rules
        # that match. Per-station bump entries are split:
        #   - direct children (bump_theme=NULL) → regular bucket
        #   - themed children (bump_theme=X)     → side index keyed by X
        # If a station has NO matching subfolder under bumps/ at all,
        # we fall back to the legacy behavior of dumping every bump
        # into the regular bucket so existing setups don't break.
        station_name = self.config["network_name"]
        self.bump_theme_index = {}        # theme_name -> [CatalogEntry] for THIS station
        self.has_per_station_bumps = False  # flips to True if any bump is in the station's folder
        # The station's own bump folder: the one its "Bump folder"
        # (bump_dir) names, else the one named after the station
        # (2026-12-01: bump_dir was ignored here, so a library station
        # set to "Random TV" still played every folder's bumps).
        own_bump_folder = self._own_bump_folder(
            ShowCatalog._library_rows_cached(io))
        # Every bump folder's own bumps, for a slot that names a bump
        # folder of its own (find_bump looks there when the station's
        # index has no bucket of that name).
        self.bump_folder_index = {}

        # Commercial Vault soft-retire: realpaths excluded from NEW plan
        # generation (the comp was split into clips; it stays on disk for
        # existing baked plans but must not be picked into new ones).
        # Loaded once per catalog build; the catalog is rebuilt each
        # generation pass so retires take effect on the next generation.
        try:
            from krevon.commercial_io import CommercialIO
            _cio = CommercialIO()
            _retired_commercials = _cio.retired_realpaths()
            # realpath → occasion (christmas, halloween, …). Occasion-tagged
            # commercials are SEASONAL: they go ONLY into their occasion pool
            # (activated by a Pool Calendar rule) and are kept OUT of the
            # year-round default rotation, so e.g. a Santa ad never airs in
            # July. Empty when none are tagged → zero behavior change.
            _commercial_occasions = _cio.occasion_map()
            # realpath → decade (1980, 1990, …) for era-matched insertion.
            _commercial_decades = _cio.decade_map()
        except Exception as _e:  # noqa: BLE001
            # Fail OPEN (empty maps) so generation never crashes — but log
            # LOUDLY: while this persists, retired ads can re-enter new plans
            # and occasion ads can air year-round (a known, visible tradeoff
            # vs. emptying every break).
            import logging as _lg
            _lg.getLogger("Krevon.catalog").warning(
                "Commercial Vault policy load failed (%s) — retired/occasion "
                "filtering DISABLED this generation; ads may mis-route.", _e)
            _retired_commercials = set()
            _commercial_occasions = {}
            _commercial_decades = {}

        # Era fallback: a show's decade inferred from its episodes that DO have
        # a year, so undated episodes (old cartoons often lack per-episode TMDB
        # air dates) still era-match — keyed by _show_decade_key (tmdb_show_id,
        # else the show's folder/derived_tag, else title).
        _show_decades = ShowCatalog._build_show_decade_map(
            ShowCatalog._library_rows_cached(io))

        for entry_dict in ShowCatalog._library_rows_cached(io):
            ce = self._library_row_to_catalog_entry(entry_dict, rotation)
            content_type = entry_dict.get("content_type") or "feature"
            # If this episode got no decade of its own, inherit its show's.
            if getattr(ce, "era_decade", None) is None:
                _sk = ShowCatalog._show_decade_key(entry_dict)
                if _sk:
                    ce.era_decade = _show_decades.get(_sk)

            if content_type == "commercial":
                _rp = entry_dict.get("realpath")
                # Authoritative ad decade lives in commercial_meta — override the
                # filename-derived guess set by _library_row_to_catalog_entry.
                ce.era_decade = _commercial_decades.get(_rp, ce.era_decade)
                if _rp in _retired_commercials:
                    continue   # soft-retired → not eligible for new plans
                _occ = _commercial_occasions.get(_rp)
                if _occ:
                    # Seasonal-only: occasion pool, never the year-round bucket.
                    self.commercial_pool_index.setdefault(_occ, []).append(ce)
                    continue
                # Side index: every commercial entry, keyed by its pool.
                pool_key = entry_dict.get("derived_tag") or ""
                self.commercial_pool_index.setdefault(pool_key, []).append(ce)

                tag = entry_dict.get("derived_tag")
                if not tag and exclude_default:
                    # Operator opted this station out of the root pool.
                    continue
                if commercial_pools_set is not None:
                    # Root-level (None/empty tag) handled above; here
                    # we only filter subfolder commercials.
                    if tag and tag not in commercial_pools_set:
                        continue
                bucket = commercial_bucket
            elif content_type == "bump":
                tag = entry_dict.get("derived_tag")
                bump_theme = entry_dict.get("bump_theme")
                if tag and not bump_theme:
                    self.bump_folder_index.setdefault(tag, []).append(ce)
                # Per-station folder mode: this entry lives under
                # bumps/{station_name}/. Direct children go to the
                # regular bucket; themed children land in the
                # bump_theme_index for find_bump to consult against
                # active Pool Calendar bump rules.
                if tag == own_bump_folder:
                    self.has_per_station_bumps = True
                    if bump_theme:
                        self.bump_theme_index.setdefault(bump_theme, []).append(ce)
                        continue  # don't put themed bumps in the regular bucket
                    # Direct child of station folder → regular bucket
                    bucket = bump_bucket
                else:
                    # Not under this station's folder. Skip during
                    # the loop; we'll decide AFTER the loop whether
                    # this station has a per-station folder at all.
                    # If it doesn't, we fall back to legacy "every
                    # bump goes in the bucket" behavior — see the
                    # post-loop block below.
                    continue
            else:  # feature, sign_off, off_air, anything else
                bucket = ce.tag  # = derived_tag

            # Phase 3b: track EVERY uuid'd entry so the global-tag
            # tag_index can resolve global_tags rules → CatalogEntry.
            # This MUST happen before the `if not bucket` skip below:
            # root-level features with no derived_tag (e.g. a flat
            # Movies/ folder) are exactly what an operator hand-picks
            # into a custom global tag and drags onto the grid. The
            # old code only cached entries that had a derived_tag
            # bucket, so hand-picked no-derived_tag content resolved
            # to ZERO candidates and the slot fell to §11 fallback
            # (a movie channel's cells, 2026-05-18). Caching by uuid is
            # consumed only by the global-tag index; clip_index
            # bucketing (below) is unchanged.
            entry_uuid = entry_dict.get("uuid")
            if entry_uuid:
                self._entry_by_uuid_cache[entry_uuid] = ce

            if not bucket:
                # Root-level features with no derived_tag aren't
                # schedulable through the normal slot-by-tag flow
                # but ARE reachable via global tags (cached above)
                # and Programming overlays by path. Skip only the
                # clip_index bucketing here.
                continue

            self.clip_index.setdefault(bucket, []).append(ce)

        # Bump legacy fallback: if we found NO bumps under
        # bumps/{station_name}/, treat all library bumps as the
        # candidate pool (existing behavior). Means installs that
        # haven't reorganized into per-station folders keep working.
        #
        # CROSS-STATION GUARD (2026-05-10 prod bug fix): exclude
        # bumps whose derived_tag matches ANY other station's
        # network_name. Without this, a station that has no
        # per-station folder of its own would pull in direct
        # children of OTHER stations' folders (e.g. bumps/CrimeTV/
        # regular.mp4 has derived_tag="CrimeTV" and bump_theme=NULL,
        # so the old logic accepted it for two household channels'
        # fallback pools). The original assumption — "first-level
        # subfolders are non-station-named" — breaks the moment any
        # subfolder IS named after a station.
        if not self.has_per_station_bumps:
            try:
                _other_station_names = {
                    s.get("network_name")
                    for s in StationManager().stations
                    if s.get("network_name")
                       and s.get("network_name") != station_name
                }
            except Exception:  # noqa: BLE001
                _other_station_names = set()
            for entry_dict in ShowCatalog._library_rows_cached(io):
                if (entry_dict.get("content_type") or "feature") != "bump":
                    continue
                # Skip themed bumps in legacy mode — they belong to
                # other stations' per-station folders. Only direct
                # children of bumps root + first-level subfolders
                # (which are non-station-named) qualify.
                if entry_dict.get("bump_theme"):
                    continue
                # Skip bumps whose top-level subfolder is another
                # station's name — that's their per-station folder,
                # not a generic theme bucket.
                tag = entry_dict.get("derived_tag")
                if tag and tag in _other_station_names:
                    continue
                ce = self._library_row_to_catalog_entry(entry_dict, rotation)
                self.clip_index.setdefault(bump_bucket, []).append(ce)

        # Off-air / sign-off / standby — pulled from station_conf
        # fields just like the legacy _build_standard path does. Without
        # this, uses_library stations have no clip_index["off_air"] /
        # ["sign_off"] entries, and get_offair() / get_signoff() return
        # None. Schedule generation then errors with "no offair content
        # configured" the moment the day-grid has any empty slot. Mirrors
        # _build_standard lines that walk these same three keys.
        try:
            if "sign_off_video" in self.config and self.config["sign_off_video"]:
                self.clip_index["sign_off"] = [CatalogEntry(
                    self.config["sign_off_video"],
                    MediaProcessor.read_clip_duration(self.config["sign_off_video"]),
                    "sign_off", content_type="sign_off",
                )]
            if "off_air_video" in self.config and self.config["off_air_video"]:
                self.clip_index["off_air"] = [CatalogEntry(
                    self.config["off_air_video"],
                    MediaProcessor.read_clip_duration(self.config["off_air_video"]),
                    "off_air", content_type="off_air",
                )]
            if "off_air_image" in self.config and self.config["off_air_image"]:
                # MIN_5 is the legacy 5-minute synthetic duration for
                # static images presented as video.
                self.clip_index["off_air_image"] = CatalogEntry(
                    self.config["off_air_image"], MIN_5,
                    "off_air", content_type="off_air",
                )
        except Exception as e:  # noqa: BLE001
            self._l.warning(
                "Off-air / sign-off init for %s failed (continuing without): %s",
                station_name, e,
            )

        self._l.info(
            "Loaded %s clip_index buckets from library for %s "
            "(%s rotation rows applied)",
            len(self.clip_index), station_name, len(rotation),
        )

        # Phase 3b: build tag_index from global_tags rules. Empty
        # pre-migration (no global_tags rows yet); after Phase 3b
        # commits, every tag's resolved content list is here keyed
        # by tag UUID. find_candidate consults this first.
        self._build_tag_index()

    def _build_tag_index(self) -> None:
        """Phase 3b: walk global_tags + global_tag_membership_rules and
        produce tag_index[tag_uuid → list[CatalogEntry]]. Performance
        timer per locked Q7 (warns if > 500ms per station).

        Optimised path (2026-05-10): does the work in a constant
        small number of SQL queries (1 for tags, 1 for rules, 1 for
        folder_ref expansion, 1 for show_ref expansion) instead of
        N queries per tag × M rules per tag. The previous
        implementation called `resolve_tag_to_items` per tag which
        opened a fresh connection and ran rule-count queries each
        time; on a 99-tag station that was ~300+ round-trips and
        landed ~600ms. Bulk pass lands in ~30-50ms typically.
        """
        import time
        import sqlite3
        from krevon.station_manager import StationManager
        from krevon.db_util import connect_db
        t0 = time.monotonic()
        try:
            db_path = StationManager().server_conf["db_path"]
        except Exception as e:  # noqa: BLE001
            self._l.debug(
                "Phase 3b tag_index: DB context unavailable (%s); skipping",
                e,
            )
            return
        try:
            with connect_db(db_path) as conn:
                conn.row_factory = sqlite3.Row
                cur = conn.cursor()
                # Schema probe — silently skip on pre-Phase-2 DBs.
                cur.execute(
                    "SELECT name FROM sqlite_master "
                    " WHERE type='table' AND name='global_tags'"
                )
                if cur.fetchone() is None:
                    cur.close()
                    return
                cur.execute(
                    "SELECT id, station_name FROM global_tags"
                )
                tags = [dict(r) for r in cur.fetchall()]
                if not tags:
                    cur.close()
                    return  # pre-migration; nothing to do
                cur.execute(
                    "SELECT tag_id, rule_type, ref_value "
                    "  FROM global_tag_membership_rules "
                    " ORDER BY tag_id, added_at"
                )
                rules = [dict(r) for r in cur.fetchall()]

                # Bucket rules by type so we can do one bulk query
                # per type rather than N individual selects.
                static_by_tag: Dict[str, List[str]] = {}
                folder_ids: set = set()
                folder_refs_by_tag: Dict[str, List[str]] = {}
                show_ids: set = set()
                show_refs_by_tag: Dict[str, List[str]] = {}
                tag_refs_by_tag: Dict[str, List[str]] = {}
                for r in rules:
                    tid, rt, rv = r["tag_id"], r["rule_type"], r["ref_value"]
                    if rt == "static_item":
                        static_by_tag.setdefault(tid, []).append(rv)
                    elif rt == "folder_ref":
                        folder_ids.add(rv)
                        folder_refs_by_tag.setdefault(tid, []).append(rv)
                    elif rt == "show_ref":
                        show_ids.add(rv)
                        show_refs_by_tag.setdefault(tid, []).append(rv)
                    elif rt == "tag_ref":
                        tag_refs_by_tag.setdefault(tid, []).append(rv)

                # Bulk-resolve folder_ref. One query for ALL folders.
                # SQLite's SQLITE_MAX_VARIABLE_NUMBER defaults to 32766
                # on 3.32+ (and 999 pre-3.32). Krevon ships with a
                # modern SQLite and current real-world catalogs have
                # ~hundreds of folders, so a single bulk query is safe.
                # If folder counts ever exceed ~30k, chunk this into
                # batches of ~1000. (Code review 2026-05-13 P2 #49.)
                folder_to_uuids: Dict[str, List[str]] = {}
                if folder_ids:
                    placeholders = ",".join("?" * len(folder_ids))
                    cur.execute(
                        f"SELECT folder_id, uuid FROM library_entries "
                        f" WHERE folder_id IN ({placeholders}) "
                        f"   AND uuid IS NOT NULL",
                        tuple(folder_ids),
                    )
                    for row in cur.fetchall():
                        folder_to_uuids.setdefault(row["folder_id"], []).append(row["uuid"])

                # Bulk-resolve show_ref. One query for ALL shows.
                show_to_uuids: Dict[str, List[str]] = {}
                if show_ids:
                    placeholders = ",".join("?" * len(show_ids))
                    try:
                        cur.execute(
                            f"SELECT ls.id AS show_id, le.uuid "
                            f"  FROM library_entries le "
                            f"  JOIN library_shows ls "
                            f"    ON ls.primary_folder_id = le.folder_id "
                            f" WHERE ls.id IN ({placeholders}) "
                            f"   AND le.uuid IS NOT NULL",
                            tuple(show_ids),
                        )
                        for row in cur.fetchall():
                            show_to_uuids.setdefault(row["show_id"], []).append(row["uuid"])
                    except sqlite3.OperationalError:
                        # library_shows may not exist on a pre-Phase-1
                        # DB — non-fatal; show_ref resolution is empty.
                        pass

                cur.close()
        except Exception as e:  # noqa: BLE001
            self._l.debug(
                "Phase 3b tag_index: bulk read failed (%s); empty index",
                e,
            )
            return

        # Direct (non-tag_ref) UUIDs per tag. Compose tag_ref edges
        # via a single fixed-point pass: tag_ref's contribution is
        # the union of its target's direct UUIDs (plus any indirect
        # contributions resolved on prior iterations). At most one
        # iteration per cycle-free tag_ref depth — typically 1-2.
        direct_uuids_by_tag: Dict[str, set] = {}
        for tid in (set(static_by_tag) | set(folder_refs_by_tag)
                    | set(show_refs_by_tag) | set(tag_refs_by_tag)):
            direct_uuids_by_tag.setdefault(tid, set())
        for tid, lst in static_by_tag.items():
            direct_uuids_by_tag[tid].update(u for u in lst if u)
        for tid, fids in folder_refs_by_tag.items():
            for fid in fids:
                direct_uuids_by_tag[tid].update(folder_to_uuids.get(fid, []))
        for tid, sids in show_refs_by_tag.items():
            for sid in sids:
                direct_uuids_by_tag[tid].update(show_to_uuids.get(sid, []))

        # Fixed-point on tag_ref edges. visited set per source tag
        # so we resolve compositions of arbitrary depth without
        # exploding on a malformed cycle (write-time guard already
        # prevents cycles, but defense-in-depth is cheap here).
        def transitive_uuids(start: str) -> set:
            out = set(direct_uuids_by_tag.get(start, ()))
            visited = {start}
            stack = list(tag_refs_by_tag.get(start, ()))
            while stack:
                t = stack.pop()
                if t in visited:
                    continue
                visited.add(t)
                out.update(direct_uuids_by_tag.get(t, ()))
                stack.extend(tag_refs_by_tag.get(t, ()))
            return out

        # Materialise tag_index keyed by tag UUID, value =
        # CatalogEntry list (looked up from the in-memory cache).
        for t in tags:
            tid = t["id"]
            uuids = transitive_uuids(tid)
            ce_list: List[Any] = []
            for u in uuids:
                ce = self._entry_by_uuid_cache.get(u)
                if ce is not None:
                    ce_list.append(ce)
            if ce_list:
                self.tag_index[tid] = ce_list

        elapsed_ms = (time.monotonic() - t0) * 1000.0
        self._l.info(
            "Phase 3b tag_index: built %d tag(s) in %.0fms",
            len(self.tag_index), elapsed_ms,
        )
        if elapsed_ms > 500:
            self._l.warning(
                "Phase 3b tag_index build exceeded 500ms threshold "
                "(per locked Q7) — investigate.",
            )

    # Process-level cache shared across all station catalog loads.
    # Key: (row_count, max_updated_at). When either changes (scan added
    # rows, or any row was UPDATE'd), the next call sees a fresh key
    # and re-fetches. On a 6-station setup this collapses 6 SELECT *
    # FROM library_entries calls per reload into 1.
    _library_rows_cache_key = None
    _library_rows_cache_data = None

    @classmethod
    def _library_rows_cached(cls, io) -> list:
        try:
            from krevon.db_util import connect_db
            with connect_db(io.db_path) as conn:
                cur = conn.cursor()
                cur.execute(
                    "SELECT COUNT(*), MAX(updated_at) FROM library_entries"
                )
                key = cur.fetchone()
                cur.close()
        except Exception:
            # On any cache-key probe failure, bypass the cache and
            # do a fresh load (correctness over performance).
            return io.list_entries(limit=0)

        if key == cls._library_rows_cache_key and cls._library_rows_cache_data is not None:
            return cls._library_rows_cache_data
        rows = io.list_entries(limit=0)
        cls._library_rows_cache_key = key
        cls._library_rows_cache_data = rows
        return rows

    @classmethod
    def invalidate_library_cache(cls):
        """Force the next _library_rows_cached call to re-fetch.
        Call after a known-mutating operation if you want to skip
        waiting for the (count, max_updated_at) probe to detect it
        (the probe will catch it anyway; this is just defensive)."""
        cls._library_rows_cache_key = None
        cls._library_rows_cache_data = None

    @staticmethod
    def _show_decade_key(row: dict):
        """Stable per-show key for the decade-inheritance map. Prefer the TMDB
        show id (globally unique); else the library derived_tag (the show's
        folder — unique per show, unlike a title that two unrelated shows can
        share or that can be NULL); else the title as a last resort. Review
        2026-06-29: keying on show_title alone risked collisions and
        missed shows with no TMDB metadata."""
        return (row.get("tmdb_show_id") or row.get("derived_tag")
                or row.get("show_title"))

    @staticmethod
    def _build_show_decade_map(rows: list) -> dict:
        """{show_key -> representative decade} derived from a show's episodes
        that HAVE a year (show_key per _show_decade_key). Used so an undated
        episode inherits its show's era for era-matched commercials. Picks each
        show's most-common decade (ties → earliest)."""
        from collections import Counter
        from krevon import commercial_era
        by_show: dict = {}
        for r in rows:
            key = ShowCatalog._show_decade_key(r)
            if not key:
                continue
            d = commercial_era.content_decade(r.get("release_year"),
                                              r.get("episode_air_date"))
            if d:
                by_show.setdefault(key, Counter())[d] += 1
        return {k: sorted(c.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
                for k, c in by_show.items()}

    @staticmethod
    def bump_folder_named(bump_dir, bumps_root=None):
        """The bumps-library folder a station's bump_dir names, or None.

        Takes what people type or pick: "Random TV", "bumps/Random TV",
        or the folder's full path on the server (under the bumps
        library root). A library station's bump folders are the
        top-level folders of the bumps root, so only the first part
        counts. The bumps root itself, or a path outside it, names no
        folder."""
        if not isinstance(bump_dir, str):
            return None
        text = bump_dir.strip().replace("\\", "/")
        if not text:
            return None
        if bumps_root and (os.path.isabs(text) or text[1:3] == ":/"):
            from krevon.media_path import _under
            rel = _under(text, bumps_root.replace("\\", "/"))
            if rel is None:
                return None
            text = rel
        elif os.path.isabs(text) or text[1:3] == ":/":
            return None
        parts = [p for p in text.split("/") if p and p != "."]
        if parts and parts[0].lower() == "bumps":
            parts = parts[1:]
        return parts[0] if parts else None

    def _bump_folder_for_slot(self, bump_dir):
        """A library station's slot that names a bump folder of its own
        plays that folder's bumps: index them under the slot's bump_dir
        (2026-12-01: there was no such bucket on a library station, so a
        slot's bump folder found no bumps at all)."""
        folders = getattr(self, "bump_folder_index", None)
        if not folders:
            return
        try:
            bumps_root = ((StationManager().server_conf or {})
                          .get("library_roots") or {}).get("bumps")
        except Exception:  # noqa: BLE001
            bumps_root = None
        wanted = self.bump_folder_named(bump_dir, bumps_root)
        if not wanted:
            return
        for folder in [wanted] + sorted(folders):
            if folder.casefold() == wanted.casefold() and folders.get(folder):
                self.clip_index[bump_dir] = list(folders[folder])
                return

    def _own_bump_folder(self, rows):
        """The folder of the bumps library this library station plays
        its bumps from: the one bump_dir names when the library has
        it, else the one named after the station. (No bumps in either:
        _load_from_library falls back to every bump, as it always has.)"""
        station_name = self.config["network_name"]
        bump_dir = self.config.get("bump_dir")
        if not (isinstance(bump_dir, str) and bump_dir.strip()):
            return station_name
        try:
            bumps_root = ((StationManager().server_conf or {})
                          .get("library_roots") or {}).get("bumps")
        except Exception:  # noqa: BLE001
            bumps_root = None
        wanted = self.bump_folder_named(bump_dir, bumps_root)
        if not wanted and self._names_bumps_root(bump_dir, bumps_root):
            # "bumps", or the bumps library's own path: no folder of it,
            # so the same as no bump_dir (it warned on every catalog
            # build; release review 2026-12-04).
            return station_name
        if wanted:
            folders = {r.get("derived_tag") for r in rows
                       if (r.get("content_type") or "") == "bump"
                       and r.get("derived_tag")}
            if wanted in folders:
                return wanted
            # Folder names are as the disk has them; forgive the case.
            for folder in sorted(folders):
                if folder.casefold() == wanted.casefold():
                    return folder
        # Once per process per station and value: the catalog is built at
        # every regen and reload, and this said the same thing each time.
        said = ShowCatalog._bump_dir_warned
        if (station_name, bump_dir) not in said:
            said.add((station_name, bump_dir))
            self._l.warning(
                "%s: its bump folder %r is not a folder of the bumps library "
                "(or has no bumps yet); using the folder named after the "
                "station, else every bump", station_name, bump_dir)
        return station_name

    @staticmethod
    def _names_bumps_root(bump_dir, bumps_root=None) -> bool:
        text = (bump_dir or "").strip().replace("\\", "/").rstrip("/")
        if text.lower() in ("bumps", "./bumps"):
            return True
        root = (bumps_root or "").replace("\\", "/").rstrip("/")
        return bool(root) and text.casefold() == root.casefold()

    @staticmethod
    def _library_row_to_catalog_entry(row: dict, rotation: dict) -> CatalogEntry:
        """Build a CatalogEntry from a library_entries dict + the
        station's rotation map. CatalogEntry is what find_candidate /
        find_bump / make_plan all consume; mirroring its shape lets
        all downstream code work unmodified."""
        import json as _json
        # hints in DB are JSON-encoded; CatalogEntry expects a list
        hints_raw = row.get("hints")
        try:
            hints = _json.loads(hints_raw) if hints_raw else []
        except Exception:
            hints = []
        rot = rotation.get(row["realpath"]) or {}
        ce = CatalogEntry(
            path=row["path"],
            duration=float(row["duration"]),
            tag=row.get("derived_tag") or "",
            hints=hints,
            count=int(rot.get("play_count") or 0),
            content_type=row.get("content_type") or "feature",
            media_type=row.get("media_type") or "video",
        )
        ce.realpath = row.get("realpath")
        ce.dbid = row.get("id")
        ce.title = row.get("title") or ce.title
        # TMDB metadata fields (mirror the catalog_entries shape so
        # downstream consumers — Mac player guide, web Guide, Now
        # Showing card — find what they expect).
        for f in ("show_title", "season_number", "episode_number",
                  "episode_title", "episode_overview",
                  "episode_air_date", "episode_still_path",
                  "tmdb_show_id", "metadata_source", "metadata_fetched_at"):
            if f in row:
                setattr(ce, f, row[f])
        # Era-match decade for CONTENT (movie release_year / TV episode_air_date).
        # Commercial entries get this overridden from commercial_meta in the
        # build loop (their authoritative decade lives there, not in the row).
        from krevon import commercial_era
        ce.era_decade = commercial_era.content_decade(
            row.get("release_year"), row.get("episode_air_date"))
        return ce


    # ------------------------------------------------------------------
    # Folder builds (stations without the universal library)

    def build_catalog(self):
        """Scan the station's folders into catalog_entries. Nothing to do
        for library stations (library_entries is their catalog) and for
        streaming ones."""
        name = self.config['network_name']
        self._l.info("Starting catalog build for %s", name)
        if self.config.get("uses_library"):
            # Also keeps a "Rebuild Catalog" click on a library station
            # (which has no content_dir) from failing.
            self._l.info("Station uses_library=true — skipping legacy "
                         "catalog rebuild (library_entries is the source "
                         "of truth)")
            return

        kind = self.config["network_type"]
        content_dir = self.config.get("content_dir")
        if kind == "guide":
            raise NotImplementedError("Guide catalog not supported yet.")
        if kind == "standard":
            self._open_file_cache(name, content_dir)
        # streaming and the rest have nothing to scan
        build = {"standard": self._build_standard, "loop": self._build_single}.get(kind)
        return build() if build else None

    def _open_file_cache(self, name, content_dir):
        """The file cache keeps durations between builds, so only new or
        changed files are probed."""
        from krevon.fluid_builder import FluidBuilder
        self._fluid = FluidBuilder()
        self._l.info("Initializing fluid file cache...")
        if not content_dir:
            raise ValueError(
                f"Station {name!r} is network_type=standard with no content_dir "
                f"and no uses_library flag — cannot build catalog. Set content_dir "
                f"or enable uses_library.")
        self._fluid.scan_file_cache(content_dir, self.config.get("media_filter", "video"))
        self._l.info("Fluid file cache updated - continuing build")

    def _build_single(self, tag="content"):
        """A loop station: every file directly in content_dir, one tag."""
        self.clip_index = {}
        self.tags = []
        media_filter = self.config.get("media_filter", "video")
        content_dir = self.config.get("content_dir")
        if not content_dir:
            raise ValueError(
                f"Station {self.config['network_name']!r} has no content_dir — "
                f"_build_single requires one. (Enable uses_library to skip the "
                f"legacy catalog path.)")
        self._l.info("Checking for media in %s for single directory with filter=%s", content_dir, media_filter)
        files = MediaProcessor._find_media(content_dir, media_filter)
        self.clip_index[tag] = MediaProcessor._process_media(files, tag, content_type="feature")
        self._l.info("Building complete - processed %s files", len(files))
        self._write_catalog()

    def _folders_named_by_config(self):
        """What the station's slots and tag overrides point at, each in
        first-seen order: programme tags, extra bump and commercial
        folders, and the start / end bumps."""
        tags, bump_dirs, commercial_dirs, starts, ends = {}, {}, {}, {}, {}

        def add_tag(name):
            # An empty name would scan the whole content folder as one
            # tag, so it counts as no tag at all.
            if not (name and isinstance(name, str) and name.strip()):
                return
            # A genre stands for its shows' folders, as it does when the
            # scheduler fills a slot; there is no folder named after it.
            from krevon.genres import GenreCatalog
            if not GenreCatalog.is_genre(name):
                tags[name] = True
                return
            for show in GenreCatalog.shows_in(name):
                if show and isinstance(show, str) and show.strip():
                    tags[show] = True

        def note_folders(where):
            if "bump_dir" in where:
                bump_dirs[where["bump_dir"]] = True
            if "commercial_dir" in where:
                commercial_dirs[where["commercial_dir"]] = True
            if "start_bump" in where:
                starts[where["start_bump"]] = True

        for day in DAYS:
            day_slots = self.config[day]
            for key in day_slots:
                slot = day_slots[key]
                if not isinstance(slot, dict):
                    kind = type(slot).__name__
                    self._l.error("Invalid slot configuration for %s[%s]: expected dict, got %s", day, key, kind)
                    self._l.error("This may be caused by media processing failures. Check logs above for errors.")
                    self._l.error("Slot value: %s", slot)
                    raise TypeError(f"Invalid slot configuration for {day}[{key}]: expected dict, got {kind}. "
                                    f"Check media processing logs for errors.")
                if "tags" in slot:
                    named = slot["tags"]
                    for one in (named if type(named) is list else [named]):
                        add_tag(one)
                # A slot can name folders without naming a tag.
                note_folders(slot)
                if "end_bump" in slot:
                    ends[slot["end_bump"]] = True

        for override in self.config.get("tag_overrides", {}).values():
            note_folders(override)
            if "end_bump" in override:
                # Registers the override's start bump as an end bump (and
                # fails without one) — kept as it has always behaved.
                ends[override["start_bump"]] = True
        return tags, bump_dirs, commercial_dirs, starts, ends

    def _build_standard(self):
        """A standard station: index every folder its slots and overrides
        name (programmes, bumps, commercials, start / end bumps), the
        coming-up-next folders and the sign-off / off-air media, then
        save it all."""
        self.clip_index = {}
        self.tags = []
        self._l.info("Standard network")
        tags, bump_dirs, commercial_dirs, starts, ends = self._folders_named_by_config()
        # Sequences (episodes in order) are kept by the sequence store.
        SequenceAPI.scan_sequences(self.config)

        # Named start and end bumps first, each in its own bucket.
        for bucket, named in (("start_bumps", starts), ("end_bumps", ends)):
            self.clip_index[bucket] = []
            for where in named:
                self._collect_bumps(bucket, where)

        self.tags = list(tags)
        added = 0
        for tag in self.tags:
            added += self._scan_directory(tag)
        if "commercial_dir" in self.config:
            added += self._scan_directory(self.config["commercial_dir"], content_type="commercial")
        if self.config.get("bump_dir"):
            added += self._scan_directory(self.config["bump_dir"], is_bumps=True, content_type="bump")
        for folder in bump_dirs:
            added += self._scan_directory(folder, is_bumps=True, content_type="bump")
        for folder in commercial_dirs:
            added += self._scan_directory(folder, content_type="commercial")
        added += self._scan_next_up()

        for key, kind, option in (("sign_off", "sign_off", "sign_off_video"),
                                  ("off_air", "off_air", "off_air_video")):
            if option in self.config:
                path = self.config[option]
                label = "sign-off" if key == "sign_off" else "off air"
                self._l.debug("Adding %s video", label)
                self.clip_index[key] = [CatalogEntry(path, _clip_seconds(path), kind, content_type=kind)]
                self._l.debug("Added %s video %s", label, path)
                added += 1
        if "off_air_image" in self.config:
            # A single entry, not a list: shown for five minutes at a time.
            path = self.config["off_air_image"]
            self._l.debug("Adding offair image")
            self.clip_index["off_air_image"] = CatalogEntry(path, MIN_5, "off_air", content_type="off_air")
            self._l.debug("Added off air image %s", path)
            added += 1

        self._l.info("Catalog build complete. Added %s clips to catalog.", added)
        self.tags = list(self.clip_index)
        self._write_catalog()

    def _scan_next_up(self):
        """Coming-up-next bumpers live in content_dir/next/<folder>, the
        folder naming what they announce, shows joined by "--":
        "--B" (next is B), "--B--C" (B, then C), "A--B" (after A comes
        B), up to four names. Each folder is its own bucket
        "next/<folder>". Returns how many clips were found."""
        next_dir = f"{self.config['content_dir']}/next"
        if not os.path.isdir(next_dir):
            return 0
        found = 0
        media_filter = self.config.get("media_filter", "video")
        for folder in os.listdir(next_dir):
            folder_path = f"{next_dir}/{folder}"
            if not os.path.isdir(folder_path):
                continue
            key = f"next/{folder}"
            self.clip_index.setdefault(key, [])
            # Files directly in the folder are read twice — once here,
            # once by the recursive pass — and both copies kept, as
            # always (it doubles their share of the picks).
            top = MediaProcessor._process_media(MediaProcessor._find_media(folder_path, media_filter),
                                                key, content_type="bump")
            nested = MediaProcessor._process_subs(folder_path, key, bumpdir=True, fluid=self._fluid,
                                                  content_type="bump", media_filter=media_filter)
            self.clip_index[key] = top + nested
            found += len(self.clip_index[key])
            self._l.info("Found %s coming-up-next bumpers in %s", len(self.clip_index[key]), key)
        return found

    def _scan_directory(self, tag, is_bumps=False, content_type="feature"):
        """Index content_dir/<tag> (all depths) under `tag`, once per
        build. A bump folder is split three ways: its pre/ and post/
        subfolders go to "<tag>-prebump" / "<tag>-postbump", the rest
        stays under the tag. Returns how many entries were added."""
        if not tag or not isinstance(tag, str) or not tag.strip():
            # Would walk the whole content folder; callers filter these
            # out, this is the backstop.
            self._l.warning(f"_scan_directory called with empty/invalid tag ({tag!r}); skipping.")
            return 0
        if tag in self.clip_index:
            return 0

        media_filter = self.config.get("media_filter", "video")
        self._l.info("Checking for media with tag=%s in content folder with filter=%s", tag, media_filter)
        folder = f"{self.config['content_dir']}/{tag}"
        # The recursive pass below covers the folder's own files too
        # (scanning them separately counted every one twice).
        self.clip_index[tag] = []
        self._l.info("--Found 0 videos in %s folder (top-level counted via _process_subs)", tag)
        self._scan_chapters(self.clip_index[tag])

        clips = MediaProcessor._process_subs(folder, tag, bumpdir=is_bumps, fluid=self._fluid,
                                             content_type=content_type, media_filter=media_filter)
        self._l.info("--Found %s videos in %s subfolders", len(clips), tag)
        self._l.debug("---- %s sub folder media listing: %s", tag, clips)
        self._scan_chapters(clips)

        if not is_bumps:
            self.clip_index[tag] += clips
            return len(self.clip_index[tag])

        pre_key, post_key = f"{tag}-{_PRE}", f"{tag}-{_POST}"
        (openers, middle, closers) = MediaProcessor._by_position(clips, _PRE, _POST)
        for bump in openers:
            bump.tag = pre_key
        for bump in closers:
            bump.tag = post_key
        self.clip_index[tag] = self.clip_index[tag] + middle
        self.clip_index[pre_key] = openers
        self.clip_index[post_key] = closers
        return len(openers) + len(middle) + len(closers)

    def _scan_chapters(self, entries):
        if self._fluid and not self.skip_chapter_scan:
            self._fluid.scan_chapters_for_entries(entries)

    def _collect_bumps(self, bucket, where):
        """A start / end bump named in the config: one file, or every
        file directly in a folder, relative to content_dir."""
        path = f"{self.config['content_dir']}/{where}"
        files = MediaProcessor._find_media(path) if os.path.isdir(path) else [path]
        found = MediaProcessor._process_media(files, bucket, fluid=self._fluid, content_type="bump")
        if not found:
            self._l.error("%s specified but not found: %s", bucket, where)
            self._l.error("File paths for %s should be relative to the content_dir", bucket)
            return
        self.clip_index[bucket].extend(found)

    # ------------------------------------------------------------------
    # Lookups

    def get_offair(self):
        # Library stations carry the off-air video only in clip_index
        # (_load_from_library never writes it to catalog_entries);
        # folder-built stations find it in the database.
        here = self.clip_index.get("off_air") if hasattr(self, "clip_index") else None
        if here:
            return here[0] if isinstance(here, list) else here
        stored = CatalogAPI.get_by_tag(self.config, "off_air")
        return stored[0] if stored else None

    def get_start_bump(self, fp):
        return self._pick_named_bump("start_bumps", fp)

    def get_end_bump(self, fp):
        return self._pick_named_bump("end_bumps", fp)

    def _pick_named_bump(self, bucket, fp):
        """The bump a slot names: the first one whose path ends with
        `fp`, else a random one from the folder called `fp`. Returns
        {"path", "duration"} or None."""
        pool = self.clip_index[bucket]
        chosen = [b for b in pool if b.path.endswith(fp)][:1]
        if not chosen:
            folder = fp.removesuffix("/")
            chosen = [b for b in pool if Path(b.path).parent.name == folder]
        if not chosen:
            return None
        # A draw even for a single match, so the random sequence (and
        # with it every later pick) stays what it has always been.
        winner = random.choice(chosen)
        return {"path": winner.path, "duration": winner.duration}

    def entry_by_fpath(self, fpath):
        return CatalogAPI.get_by_path(self.config, fpath)

    # ------------------------------------------------------------------
    # Picks

    def _lowest_count(self, candidates):
        """A random one of the least-played candidates (ties keep the
        candidates' order, which the random draw depends on)."""
        fewest, tied = None, []
        for c in candidates:
            if fewest is None or c.count < fewest:
                fewest, tied = c.count, [c]
            elif c.count == fewest:
                tied.append(c)
        return random.choice(tied)

    def _pool(self, tag):
        """The entries a tag stands for: a global tag (UUID) through
        tag_index, else the clip_index bucket. None when neither has any.
        The two never collide: folder tags are not UUIDs."""
        found = self.tag_index.get(tag)
        if found is not None and len(found):
            return found
        found = self.clip_index.get(tag)
        if found is not None and len(found):
            return found
        return None

    def get_all_by_tag(self, tag):
        return self._pool(tag)

    def find_candidate(self, tag, seconds, when):
        """A programme for `tag` shorter than `seconds` that may air at
        `when`, least played first; its play count goes up by one here.
        None when the tag has no entries at all."""
        pool = self._pool(tag)
        if pool is None:
            return None
        allowed = MediaProcessor._test_candidate_hints
        fitting = [e for e in pool
                   if e.duration < seconds and e.duration >= 1 and allowed(e.hints, when)]
        if not fitting:
            raise MatchingContentNotFound(
                f"Could not find candidate video for tag={tag} under {seconds} in len - "
                f"maybe add some shorter content?")
        chosen = self._lowest_count(fitting)
        chosen.count += 1
        return chosen

    def _augment_candidates(self, candidates, key, seconds, when):
        """Add the fitting clips of bucket `key` (if there is one) to
        `candidates`, in place, and return it."""
        if key in self.clip_index:
            candidates += _fitting(self.clip_index[key], seconds, when)
        return candidates

    def _themed_bumps(self, when):
        """Bumps the Pool Calendar's bump rules add at `when` for a station
        with its own bump folder, and whether a rule wants them instead of
        the regular ones. A failing lookup keeps what it found so far."""
        themed: list = []
        replace = False
        if not getattr(self, "has_per_station_bumps", False):
            return themed, replace
        try:
            if when:
                # Rules depend on the date only: one lookup per day.
                day = when.date().isoformat()
                rules = self._pc_bumps_cache.get(day)
                if rules is None:
                    from krevon.programming.pool_calendar_io import PoolCalendarIO
                    rules = PoolCalendarIO().bump_themes_for(when) or []
                    self._pc_bumps_cache[day] = rules
                seen = set()
                for rule in rules:
                    theme = rule.get("theme")
                    if not theme or theme in seen:
                        continue
                    seen.add(theme)
                    clips = (self.bump_theme_index or {}).get(theme) or []
                    if rule.get("behavior") == "replace":
                        replace = True
                    themed.extend(clips)
        except Exception as e:  # noqa: BLE001
            self._l.warning("Bump calendar lookup failed (non-fatal): %s", e)
        return themed, replace

    def find_bump(self, seconds, when, position=None, bump_tag=None, lookahead=None):
        """A bump shorter than `seconds` for `when`, least played first.

        `position` "prebump" / "postbump" uses that bucket of the bump
        folder when it has any (anything else: the folder's other bumps).
        `lookahead` [current show, next, then, then] adds the matching
        coming-up-next bumpers to the pool alongside the regular ones."""
        # Library stations may have no bump_dir; their bumps sit in "bumps".
        bump_tag = bump_tag or self.config.get("bump_dir") or "bumps"
        if not self.clip_index.get(bump_tag):
            self._bump_folder_for_slot(bump_tag)
        themed, replace = self._themed_bumps(when)
        if not (self.clip_index.get(bump_tag) or []) and not themed:
            raise NoFillerContentFound("Can't find filler - add bumps...")

        base_tag = bump_tag
        if position in (_PRE, _POST):
            positioned = f"{bump_tag}-{position}"
            if self.clip_index.get(positioned):
                base_tag = positioned

        if replace and themed:
            # e.g. "only Christmas bumps on this station in December"
            source = themed
        else:
            source = (self.clip_index.get(base_tag) or []) + themed
        if replace and not source:
            self._l.warning(
                "Bump replace rule active for %s but no themed clips found; "
                "falling back to regular bumps", self.config.get("network_name"))
            source = self.clip_index.get(base_tag) or []

        allowed = MediaProcessor._test_candidate_hints
        candidates = [e for e in source
                      if e.duration < seconds and e.duration >= 1 and allowed(e.hints, when)]
        if lookahead:
            for key in _next_up_keys(lookahead):
                candidates = self._augment_candidates(candidates, key, seconds, when)
        if not candidates:
            raise MatchingContentNotFound(
                f"Could not find candidate video for tag={base_tag} under {seconds} in len - "
                f"maybe add some shorter content?")
        return self._lowest_count(candidates)

    def _era_match_feature_default(self) -> bool:
        """The house-wide Features toggle (features.commercial_era_match, default
        on) read from server_conf — the default a station inherits when it
        hasn't set its own commercial_era_match override. Read once per catalog
        build and cached; never breaks generation on a config-read error."""
        g = getattr(self, "_era_match_global", None)
        if g is None:
            try:
                from krevon.station_manager import StationManager
                feats = (StationManager().server_conf or {}).get("features") or {}
                g = bool(feats.get("commercial_era_match", True))
            except Exception:   # noqa: BLE001
                g = True
            self._era_match_global = g
        return g

    def _era_filter_commercials(self, pool, content_decade):
        """Era-matched insertion: restrict the commercial pool to the playing
        content's decade (± a configured tolerance). NULL-decade ads are
        any-era wildcards (kept unless strict). Returns `pool` unchanged when
        era-matching is off (per-station opt-in, default off) or the content
        decade is unknown. NON-STRICT never goes silent — it widens the window
        by a decade, then falls back to the full pool so a thin-era show still
        airs ads. STRICT holds the era line (may degrade to BRB upstream)."""
        # Resolution: a station's own commercial_era_match (if explicitly set)
        # OVERRIDES the house-wide Features toggle; otherwise inherit the global
        # default (features.commercial_era_match, default on).
        era_match = self.config.get("commercial_era_match")
        if era_match is None:
            era_match = self._era_match_feature_default()
        if not content_decade or not era_match:
            return pool
        tol = int(self.config.get("commercial_era_tolerance") or 0)
        strict = bool(self.config.get("commercial_era_strict"))

        # NULL-decade ads are era-neutral — always eligible (unless strict),
        # mixed in alongside whatever in-era ads we find.
        wildcards = [] if strict else [ce for ce in pool
                                       if getattr(ce, "era_decade", None) is None]

        def real_in(window):
            lo, hi = content_decade - window * 10, content_decade + window * 10
            return [ce for ce in pool
                    if getattr(ce, "era_decade", None) is not None
                    and lo <= ce.era_decade <= hi]

        # Prefer the exact decade (± configured tolerance); widen one more decade
        # only if that pool is empty. Widening is driven by REAL in-era ads (not
        # wildcard presence), so a missing decade reaches its neighbour instead
        # of getting stuck on a lone era-neutral ad.
        for window in (tol, tol + 1):
            real = real_in(window)
            if real:
                return real + wildcards
        # No in-era ads at any window: non-strict never goes silent (full pool);
        # strict holds the era line (empty → BRB upstream).
        return [] if strict else pool

    def _holiday_share(self, when):
        """Percent of ads the active holiday rules want on `when`'s date
        (None = no commercial rule active). One DB read per day."""
        key = when.date().isoformat()
        if key not in self._pc_share_cache:
            try:
                from krevon.programming.pool_calendar_io import PoolCalendarIO
                self._pc_share_cache[key] = PoolCalendarIO().commercial_share_for(when)
            except Exception as e:  # noqa: BLE001
                self._l.warning("Pool calendar share lookup failed (non-fatal): %s", e)
                self._pc_share_cache[key] = None
        return self._pc_share_cache[key]

    def _era_holiday_pool(self, pool, content_decade):
        """Holiday ads for this content's era — in-era (± tolerance) plus
        era-neutral ones; when this decade has none, the NEAREST decades
        that do (2026-11-14: better to borrow holiday ads from other eras
        than to have none) — the holiday share beats the era line. A
        station set to strict era keeps its line."""
        era_match = self.config.get("commercial_era_match")
        if era_match is None:
            era_match = self._era_match_feature_default()
        if not content_decade or not era_match:
            return list(pool)
        tol = int(self.config.get("commercial_era_tolerance") or 0)
        strict = bool(self.config.get("commercial_era_strict"))
        wildcards = [] if strict else [ce for ce in pool
                                       if getattr(ce, "era_decade", None) is None]
        for window in range(tol, 13):          # widen a decade at a time
            lo, hi = content_decade - window * 10, content_decade + window * 10
            real = [ce for ce in pool if getattr(ce, "era_decade", None) is not None
                    and lo <= ce.era_decade <= hi]
            if real:
                return real + wildcards
            if strict and window >= tol + 1:
                break
        return wildcards

    def _holiday_or_regular(self, regular, holiday, share, content_decade):
        """This ad slot's pool: the holiday ads while they're below their
        share of the slots decided so far, else the regular ads. Counting
        (not dice) lands the share exactly, deterministically."""
        hpool = self._era_holiday_pool(holiday, content_decade)
        rpool = self._era_filter_commercials(regular, content_decade) if regular else []
        self._hol_slots += 1
        if hpool and (not rpool or self._hol_picks < share / 100.0 * self._hol_slots):
            self._hol_picks += 1
            return hpool
        return rpool or hpool

    def find_commercial(self, seconds, when, commercial_dir, content_decade=None):
        # Same v1.5 fallback as find_bump — uses_library stations don't
        # carry commercial_dir in their station_conf, and
        # _load_from_library buckets commercials under either the
        # configured commercial_dir OR the literal "commercials"
        # fallback. Without this guard, generating schedule on a
        # fresh standard station KeyErrors here.
        com_tag = commercial_dir if commercial_dir else (self.config.get("commercial_dir") or "commercials")

        # Pool Calendar (2026-04-23): if any pool calendar rules are
        # active at `when`, augment the commercial bucket with their
        # pools' clips. Keeps the union per-call so generation for a
        # December 25th slot picks up the Christmas rule even if we're
        # generating it on November 30th.
        #
        # Only applies to:
        #   - library-using stations (commercial_pool_index was built
        #     in _load_from_library; non-library stations get an empty
        #     dict by default and skip the union)
        #   - stations that actually air commercials (commercial_free
        #     skips this whole code path upstream in make_reel_block)
        #
        # Holidays are house-wide (2026-11-14): a station's pool
        # picks shape only its year-round mix. An explicit
        # `commercial_pools: []` ("only the root-level pool") used to shut
        # the rule pools out too — Random TV and its Era Test got NO
        # Thanksgiving ads while every other station got 50 %.
        pool_index = getattr(self, "commercial_pool_index", None)
        raw_pools = self.config.get("commercial_pools")
        injected_clips = []
        if pool_index:
            try:
                # Cache hit: pools_for(when) depends only on date, so
                # one DB read per day instead of per slot.
                if when:
                    _date_key = when.date().isoformat()
                    rule_pools = self._pc_pools_cache.get(_date_key)
                    if rule_pools is None:
                        from krevon.programming.pool_calendar_io import PoolCalendarIO
                        rule_pools = PoolCalendarIO().pools_for(when) or set()
                        self._pc_pools_cache[_date_key] = rule_pools
                else:
                    rule_pools = set()
                if rule_pools:
                    # Avoid double-adding pools the station already
                    # has in its regular bucket.
                    station_pools_set = set(raw_pools) if raw_pools else None
                    for pool_name in rule_pools:
                        if station_pools_set is not None and pool_name in station_pools_set:
                            continue  # already in clip_index[com_tag]
                        injected_clips.extend(pool_index.get(pool_name, []))
            except Exception as e:  # noqa: BLE001
                # Calendar lookup must not break commercial selection
                self._l.warning("Pool calendar lookup failed (non-fatal): %s", e)

        regular = self.clip_index.get(com_tag) or []
        full = regular + injected_clips
        if not full:
            raise NoFillerContentFound(f"Can't find filler content in {com_tag} - please add commercials.")

        # Holiday share (2026-11-14): while a holiday rule is active its ads
        # take a SET share of the break (default 50 %), not whatever their
        # pile size happens to give against everything else.
        if injected_clips and when:
            share = self._holiday_share(when)
            if share is not None:
                pick = self._holiday_or_regular(regular, injected_clips, share,
                                                content_decade)
                if pick:
                    saved = self.clip_index.get(com_tag, [])
                    try:
                        self.clip_index[com_tag] = pick
                        return self.find_candidate(com_tag, seconds, when)
                    except MatchingContentNotFound:
                        pass    # nothing that short in this pool — the
                                # regular path below decides the slot
                    finally:
                        self.clip_index[com_tag] = saved

        # Era-matched insertion: narrow the pool to the playing content's decade
        # (no-op when off / decade unknown). find_candidate reads clip_index[tag]
        # directly, so swap the effective pool in for the call, then restore —
        # same pattern the Pool-Calendar injection above relies on.
        pool = self._era_filter_commercials(full, content_decade)
        if not pool:
            # Strict era matching with no ad of this decade: the break
            # falls back the way an empty pool does (find_candidate would
            # return None, and the break builder needs a reel).
            raise NoFillerContentFound(
                f"No commercials in {com_tag} match the {content_decade}s "
                "(strict era matching).")
        saved = self.clip_index.get(com_tag, [])
        try:
            self.clip_index[com_tag] = pool
            chosen = self.find_candidate(com_tag, seconds, when)
        finally:
            self.clip_index[com_tag] = saved
        if chosen is None:
            raise NoFillerContentFound(f"Can't find filler content in {com_tag}.")
        return chosen


    # ------------------------------------------------------------------
    # Breaks

    def _break_bumps(self, when, target_duration, bump_dir, lookahead):
        """The opening and closing bump of one break. (An "autobump" block
        a station file may still carry is retired: nothing reads it.)"""
        def regular(position):
            return self.find_bump(target_duration, when, position, bump_tag=bump_dir, lookahead=lookahead)

        return regular(_PRE), regular(_POST)

    def make_reel_block(self, when, bumpers=True, target_duration=120, commercial_dir=None, bump_dir=None,
                        lookahead=None, content_decade=None):
        """One break of about `target_duration` seconds: an opening bump,
        commercials (bumps on a commercial-free station), a closing bump.
        It stops once less than a tenth of the target is left, so a break
        can run a little over; over many breaks that evens out."""
        opener = closer = None
        left = target_duration
        if bumpers:
            opener, closer = self._break_bumps(when, target_duration, bump_dir, lookahead)
            left -= opener.duration
            left -= closer.duration

        reels = []
        while left > (target_duration * 0.1):
            if self.config["commercial_free"]:
                reel = self.find_bump(target_duration, when, None, bump_dir, lookahead=lookahead)
            else:
                reel = self.find_commercial(target_duration, when, commercial_dir, content_decade=content_decade)
            left -= reel.duration
            reels.append(reel)
        return ReelBlock(opener, reels, closer)

    def _commercial_free_fill(self, when, length, bump_dir=None):
        """The time a show leaves free on a commercial-free station
        (2026-12-07): a few bumps, up to the station's break length
        (each once, least played first), then the Station ID for the
        rest: the be-right-back filler, which the TVs play as the
        station's Station ID loop. The Coming Up card is not here: it is
        the block's last clip (LiquidBlock.make_plan), right before the
        next show. One pod, so the show before it plays straight through."""
        allowance = min(float(length), float(self.config.get("break_duration") or 120))
        bumps, used = [], 0.0
        while allowance - used >= 1:
            try:
                bump = self.find_bump(allowance - used, when, "fill", bump_tag=bump_dir)
            except (MatchingContentNotFound, NoFillerContentFound):
                break
            if bump is None or bump in bumps:
                break
            bump.count += 1
            bumps.append(bump)
            used += bump.duration
        rest = float(length) - used
        filler = self.config.get("be_right_back_media") or self.config.get("standby_image")
        if rest > 0 and filler:
            bumps.append(CatalogEntry(filler, duration=rest, tag="brb"))
        return [ReelBlock(None, bumps, None)]

    def make_reel_fill(self, when, length, use_bumpers=True, commercial_dir=None, bump_dir=None, strict_count=None,
                       lookahead=None, content_decade=None):
        """Fill `length` seconds of break time, as a list of ReelBlocks.

        Whole breaks first (break_duration each; all of `length` in one
        when break_strategy is "end"; `length / strict_count` each, at
        most strict_count of them, when a count is given) while they fit.
        Then single commercials or bumps that fit what is left, and the
        last gap — however small — is the be-right-back picture (or the
        standby image), so the slot never ends in dead air."""
        if self.config.get("commercial_free"):
            return self._commercial_free_fill(when, length, bump_dir)
        per_break = self.config["break_duration"]
        if self.config.get("break_strategy", None) == "end":
            per_break = length
        elif strict_count:
            per_break = length / strict_count

        left = length
        blocks = []
        while left:
            block = None
            try:
                block = self.make_reel_block(when, use_bumpers, per_break, commercial_dir=commercial_dir,
                                             bump_dir=bump_dir, lookahead=lookahead,
                                             content_decade=content_decade)
            except (MatchingContentNotFound, NoFillerContentFound):
                # NoFillerContentFound: the station's commercial pool is
                # empty (all seasonal, or retired in the Commercial
                # Vault) — handled like a pool with nothing short enough.
                self._l.debug("Could not find matching content for %s seconds - will attempt to fill with BRB", left)
            if not (block and left - block.duration > 0):
                break
            left -= block.duration
            blocks.append(block)
            if strict_count and len(blocks) >= strict_count:
                break

        singles = []
        while left:
            single = None
            try:
                single = self.find_commercial(seconds=left, when=when, commercial_dir=commercial_dir,
                                              content_decade=content_decade)
            except (MatchingContentNotFound, NoFillerContentFound):
                if left > self.min_gap:
                    self._l.debug("Could not find matching content for %s seconds - will attempt to fill with BRB",
                                  left)
            if not single:
                break
            singles.append(single)
            left -= single.duration

        # Pad whatever is still uncovered, measured from what was placed
        # (not from `left`, so a rounding difference is covered too).
        uncovered = length - sum(r.duration for r in blocks + singles)
        if uncovered > 0:
            filler = self.config.get("be_right_back_media") or self.config.get("standby_image")
            if filler:
                singles.append(CatalogEntry(filler, duration=uncovered, tag="brb"))

        blocks.append(ReelBlock(None, singles, None))
        return blocks
