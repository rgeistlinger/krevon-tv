"""Tag-pool picker for the Programming overlay scheduler integration.

Given a tag name, a slot duration, and a current time, picks the
catalog entry that should fill the slot. Used by the override pass
in LiquidSchedule._fluid (M2) when a slot has been claimed by a
station_slot_override of source_type='tag_pool'.

Algorithm (matches the kickoff spec):
  1. Get all tag_assignments for the tag name
  2. Look up CatalogEntry by item_path for each
  3. Filter to entries that fit the slot duration
     (entry.duration <= slot_duration_seconds)
  4. Soft min-days check: prefer entries last_played_at older than
     min_days_between_repeats; if NONE satisfy that, fall through
     to the full pool (log a warning) — the constraint is soft
  5. Pick lowest play_count from the filtered pool
  6. Tiebreak by oldest last_played_at (NULL = oldest), then by
     item_path lexicographically (stable across runs)

Returns the picked CatalogEntry, or None if the pool is empty /
no entries fit the slot.

Important: this picker does NOT increment play_count. That happens
in the air-time credit agent (M2 wires it up) when a block with
override_id != NULL airs.
"""

from __future__ import annotations

import datetime
import logging
import time
import zlib
from typing import Optional

_log = logging.getLogger("Krevon.programming.picker")

# Per-pass pool cache (2026-09-26 late). A fill rebuild calls the
# picker once per chunk — ~1,400 times for a month horizon — and every
# call re-queried, re-hydrated and re-parsed the ENTIRE pool (9,315
# entries on the Random tag), ~240ms of pure-Python per pick. That
# pinned the GIL hard enough to convoy the web server's event loop:
# heavy endpoints (/summary, /studio/*) starved into timeouts while a
# whale regen ran (requirement: nothing, not even a regen, may pin the
# server). The pool's ledger state is effectively static
# WITHIN a pass — the pass's own picks ride the caller's
# `recent_picks` map, never the ledger — so the hydrated, pre-parsed
# pool is cached briefly and each pick only re-sorts it against the
# live `recent` map. Ranking order is unchanged.
_POOL_CACHE: dict = {}
_POOL_CACHE_TTL_S = 120.0


def _pool_rows_from_global_tag(tag_uuid: str,
                                station_name: Optional[str] = None
                                ) -> Optional[list]:
    """Phase 3.5 helper: produce a `[{item_path, play_count,
    last_played_at}]` list (same shape as
    `ProgrammingIO.get_items_for_tag`) sourced via the global_tags
    primitive instead of the legacy `tag_assignments` table.

    Resolves the tag's membership rules through `TagsIO`, then for
    each library entry hydrates play_count + last_played_at from
    `station_rotation` for the picker's LRU sort. Returns None if
    the tag doesn't exist in `global_tags`; `[]` if it exists but
    expands to zero items (legitimate empty pool).

    Falls open on any unexpected error — caller will route through
    the legacy lookup as a fallback.
    """
    try:
        from krevon.tags_io import TagsIO
        from krevon.library_io import LibraryIO
    except Exception as e:  # noqa: BLE001
        _log.debug("_pool_rows_from_global_tag: import fail (%s)", e)
        return None
    try:
        tio = TagsIO()
        if tio.get_tag(tag_uuid, include_rules=False) is None:
            return None  # not a global_tag — caller falls through
        items = tio.resolve_tag_to_items(tag_uuid)
        if not items:
            return []
    except Exception as e:  # noqa: BLE001
        _log.warning(
            "_pool_rows_from_global_tag: resolve failed for %s (%s)",
            tag_uuid, e,
        )
        return None

    # Hydrate per-path play_count + last_played_at from
    # station_rotation — THIS station's rows when the caller names it:
    # stations live in their own bubbles (2026-10-10: one network never
    # cared that another aired the same rerun the same week). Unnamed
    # callers keep the cross-station view. Same logic as
    # ProgrammingIO.get_items_for_tag's tag_assignments-derived
    # counters but sourced from rotation rather than per-(tag,item)
    # rows.
    paths = [it.get("realpath") or it.get("path") for it in items]
    paths = [p for p in paths if p]
    if not paths:
        return []
    try:
        from krevon.db_util import connect_db
        io = LibraryIO()
        rows: list = []
        with connect_db(io.db_path) as conn:
            cur = conn.cursor()
            placeholders = ",".join("?" * len(paths))
            # Aggregate across stations: max(play_count) +
            # max(last_played_at). The picker only cares about
            # global recency for LRU rotation.
            scope, args = "", tuple(paths)
            if station_name:
                scope, args = " AND station = ?", tuple(paths) + (station_name,)
            cur.execute(
                f"SELECT realpath, "
                f"       COALESCE(SUM(play_count), 0) AS pc, "
                f"       MAX(last_played_at) AS lpa "
                f"  FROM station_rotation "
                f" WHERE realpath IN ({placeholders}){scope} "
                f" GROUP BY realpath",
                args,
            )
            rotation = {r[0]: (r[1], r[2]) for r in cur.fetchall()}
            cur.close()
        for p in paths:
            pc, lpa = rotation.get(p, (0, None))
            rows.append({
                "item_path": p,
                "play_count": pc,
                "last_played_at": lpa,
            })
        return rows
    except Exception as e:  # noqa: BLE001
        _log.warning(
            "_pool_rows_from_global_tag: rotation hydrate failed (%s)", e,
        )
        # Best effort: return entries with zero counts so the picker
        # can still work, just without rotation history.
        return [{"item_path": p, "play_count": 0, "last_played_at": None}
                for p in paths]


def shuffle_key(station_name: Optional[str], path: Optional[str]) -> int:
    """The pool's fixed pseudo-random order, per station: the same
    pool spreads differently on each channel. No station = the old
    path-only order."""
    key = (path or "") if not station_name else f"{station_name}\0{path or ''}"
    return zlib.crc32(key.encode("utf-8"))


def _rank_pool_base(base, recent, tag_name):
    """LRU-rank a cached pool base against the live in-flight map.

    `base` rows are (entry, ledger_play_count, ledger_dt, crc) with the
    ledger timestamp pre-parsed and the path CRC pre-computed — the
    only per-pick signal is `recent` (this pass's own picks), so the
    sort is all that runs per call. Ordering is identical to the
    historical in-line sort:

      primary:    most_recent_pick_dt ASC
                  (never-picked > picked-long-ago > picked-recently)
      secondary:  ledger play_count ASC
      tertiary:   crc32(station + path) ASC — deterministic pseudo-random
                  spread, its own order on each station (two stations
                  on one tag aired the same schedule — Random TV and its
                  clone, 2026-10-10)
                  (lex order surfaced ALL of show A before ANY of show
                  B and produced 194 fallback fires across 3 shows on
                  v2test 2026-05-10; CRC interleaves shows in the
                  LRU-front group while staying fully deterministic)
      quaternary: path ASC (stable final tiebreak)

    most_recent_pick_dt = max(ledger last_played_at, in-flight pick).
    min_days_between_repeats is encoded by the LRU rank itself: a path
    picked in the last min_days naturally sorts after one picked
    longer ago."""
    def sort_key(c):
        entry, ledger_count, ledger_dt, crc = c
        in_flight_dt = recent.get(entry.path)
        cands_dt = [d for d in (ledger_dt, in_flight_dt) if d is not None]
        most_recent = max(cands_dt) if cands_dt else datetime.datetime.min
        return (most_recent, ledger_count, crc, entry.path)

    ranked = [c[0] for c in sorted(base, key=sort_key)]
    _log.info(
        "pick_candidates_for_slot: tag='%s' produced %d ranked candidates "
        "(top: %s, %.0fs duration)",
        tag_name, len(ranked),
        ranked[0].path,
        ranked[0].duration if ranked[0].duration is not None else -1.0,
    )
    return ranked


def pick_candidates_for_slot(
    tag_name: str,
    when: datetime.datetime,
    min_days_between_repeats: int = 7,
    recent_picks=None,
    exclude_paths=None,
    prog_io=None,
    slot_duration_seconds: Optional[float] = None,
    station_name: Optional[str] = None,
):
    """Phase 6a entry point — return the FULL ranked candidate list
    for a tag pool, in LRU-sort order. The caller decides which
    candidate to use based on its own constraints (e.g.
    ``_try_apply_override`` walks the list testing each candidate's
    extension against hard-pin boundaries).

    Compared to ``pick_for_slot`` (the legacy shim below):

    - **No duration filter.** Phase 6a (per
      ``KREVON_OVERRIDES_REDESIGN.md`` §2 / §5) drops the
      ``entry.duration <= slot_duration_seconds`` filter that was
      silently excluding long pool members from override slots.
      Type 1 overrides are content-driven; the picker doesn't
      pre-judge what fits.
    - **Returns a list, not a single entry.** Each element is a
      ``CatalogEntry`` ranked by the same LRU sort the legacy
      picker used (least-recently-picked first; ties by ledger
      play_count; final tie by path lex order for determinism).
      Empty pool / unresolvable pool returns ``[]``.

    ``slot_duration_seconds`` is accepted (for log clarity only)
    but ignored by the ranking logic. Kept in the signature for
    callers that want to pass it through; defaults to ``None``.

    See ``pick_for_slot`` for the field-by-field meaning of the
    other parameters — they behave identically.
    """
    recent: dict = dict(recent_picks or {})
    if exclude_paths:
        # Paths in exclude get an effectively-infinite "last picked"
        # timestamp so they always sort to the back. Same effect as
        # the old hard-exclude when the pool has alternatives;
        # automatically rotates back into the pool when those have
        # all been used at least once (legitimate pool exhaustion).
        #
        # OVERWRITE — not setdefault — so a caller that passed both
        # `recent_picks` and `exclude_paths` for the same path gets
        # the exclusion they asked for. Pre-2026-05-13 the
        # setdefault preserved the caller's earlier timestamp and
        # quietly turned exclude_paths into a no-op for that path.
        # (Code review P1 #54.)
        far_future = datetime.datetime.max
        for p in exclude_paths:
            recent[p] = far_future
    # Cached pool: skip the query + hydration entirely and just
    # re-rank against this pass's live `recent` map.
    cache_key = (tag_name, station_name or "")
    cached = _POOL_CACHE.get(cache_key)
    if cached and (time.monotonic() - cached[0]) < _POOL_CACHE_TTL_S:
        return _rank_pool_base(cached[1], recent, tag_name)
    # Lazy-import to avoid pulling these into module-load time
    # (programming_io reaches into StationManager which reaches into
    # a lot of catalog-time machinery).
    from krevon.programming_io import ProgrammingIO
    from krevon.catalog_io import CatalogIO

    # Reuse a caller-supplied ProgrammingIO when given. Constructing
    # a fresh one runs CREATE TABLE IF NOT EXISTS + a DELETE cleanup,
    # which contends for SQLite's writer slot. When the scheduler's
    # generation transaction is holding that slot, each fresh
    # constructor sits at the busy_timeout (5s) before returning.
    # 5s × N override-applied slots was the dominant remaining
    # schedule-gen bottleneck (2026-05-09) — passing prog_io from
    # generate_range_v2 collapses it to ~0ms per call.
    # Phase 3.5 (2026-05-10): override source_ref values were
    # rewritten from legacy tag NAMES to global_tags UUIDs. Detect the
    # UUID form and resolve via TagsIO + library/station_rotation
    # instead of the legacy tag_assignments path. Both forms yield
    # the same pool_rows shape: [{item_path, play_count, last_played_at}].
    prog = prog_io if prog_io is not None else ProgrammingIO()
    pool_rows = None
    try:
        from krevon.tag_resolver import is_uuid as _is_uuid, to_uuid as _to_uuid
        if _is_uuid(tag_name):
            pool_rows = _pool_rows_from_global_tag(tag_name, station_name)
        else:
            # NAME-form pools (2026-09-25): conf cells — and the rules
            # converted from them — often carry the tag NAME
            # ('sitcoms', 'Beef') rather than the uuid. The conf
            # generation path resolves names before its tag_index
            # lookup, so the pool picker must too. Found when Sitcom TV
            # and Drama TV graduated with ZERO rule-attributed blocks:
            # their name-form pools fell through to the legacy
            # tag_assignments table (empty for library tags) and every
            # slot silently deferred to the conf path.
            _u = _to_uuid(tag_name)
            if _u:
                rows = _pool_rows_from_global_tag(_u, station_name)
                if rows:
                    pool_rows = rows
    except Exception as e:  # noqa: BLE001
        _log.debug(
            "pick_candidates_for_slot: UUID-form resolution failed for %s "
            "(%s); falling back to legacy tag_assignments lookup",
            tag_name, e,
        )
    if pool_rows is None:
        pool_rows = prog.get_items_for_tag(tag_name)
    if not pool_rows:
        _log.warning(
            "pick_candidates_for_slot: tag '%s' has no assignments",
            tag_name,
        )
        return []

    # Hydrate CatalogEntry objects for each item_path. We need
    # entry.duration for the fit check + entry.realpath for playback.
    # Batch the library lookup so a 100-item pool isn't 100 separate
    # connections + queries.
    catio = CatalogIO()
    paths = [row["item_path"] for row in pool_rows]
    library_hits = _lookup_entries_batch(paths)  # path → CatalogEntry-shaped

    candidates = []
    for row in pool_rows:
        path = row["item_path"]
        entry = library_hits.get(path)
        if entry is None:
            # Library miss — try legacy per-station catalog (one query).
            entry = catio.get_entry_by_any_station(path) if hasattr(
                catio, "get_entry_by_any_station"
            ) else None
            if entry is None:
                entry = _lookup_first_matching_entry(catio, path)
        if entry is None:
            _log.debug(
                "pick_candidates_for_slot: catalog entry for '%s' not found",
                path,
            )
            continue
        candidates.append((entry, row["play_count"], row["last_played_at"]))

    if not candidates:
        _log.warning(
            "pick_candidates_for_slot: tag '%s' had %d assignments but none "
            "resolve to live catalog entries — pool unusable",
            tag_name, len(pool_rows),
        )
        return []

    # Phase 6a: NO duration filter. The caller (e.g.
    # _try_apply_override) decides feasibility per-candidate based
    # on its own hard-pin boundaries. Pre-Phase-6a code dropped
    # candidates whose duration exceeded slot_duration_seconds; that
    # silently excluded 5/13 movies from Crime TV's CRIME MOVIES
    # pool because they ran longer than the override's authored
    # 120-min slot.

    # Filter out candidates with no duration metadata — those are
    # unschedulable in any block since plan-build needs duration.
    # (Different from the dropped duration-fit filter; this is data
    # hygiene, not a hard cap.)
    candidates = [c for c in candidates if c[0].duration is not None]
    if not candidates:
        _log.warning(
            "pick_candidates_for_slot: tag '%s' has no candidates with "
            "duration metadata — pool unusable",
            tag_name,
        )
        return []

    # Build the cache-shaped base: pre-parse each ledger timestamp and
    # pre-compute each path CRC ONCE per pool refresh instead of once
    # per pick — the ranking itself (order and tiebreaks documented on
    # _rank_pool_base) is unchanged.
    base = []
    for entry, ledger_count, last in candidates:
        ledger_dt = _parse_db_dt(last) if last else None
        crc = shuffle_key(station_name, entry.path)
        base.append((entry, ledger_count, ledger_dt, crc))
    _POOL_CACHE[cache_key] = (time.monotonic(), base)
    return _rank_pool_base(base, recent, tag_name)


def pick_for_slot(
    tag_name: str,
    slot_duration_seconds: float,
    when: datetime.datetime,
    min_days_between_repeats: int = 7,
    recent_picks=None,
    exclude_paths=None,
    prog_io=None,
    station_name: Optional[str] = None,
):
    """Legacy single-pick shim over ``pick_candidates_for_slot``.

    Returns the top-ranked candidate from the LRU-sorted list (or
    ``None`` if the pool is empty / unusable). Kept for callers
    that haven't yet migrated to walking the candidate list (V1
    ``liquid_schedule`` paths, several test harnesses, the
    ``scheduler_v2`` override application pre-Phase-6a-layer-2).

    **Behavior change from pre-Phase-6a:** the ``slot_duration_seconds``
    parameter no longer filters the pool. The picker may now return
    candidates longer than the slot. Callers that need
    duration-fit semantics (the legacy "single-pick, fixed-end"
    override flow) MUST themselves check ``content.duration`` before
    using the result, or migrate to ``pick_candidates_for_slot`` and
    walk candidates with their own feasibility test.

    For the Phase 6a / Type 1 override flow this shim is a stepping
    stone: layer 2 of Phase 6a will call ``pick_candidates_for_slot``
    directly and walk the list to handle the extension + hard-pin
    fallback. Until then, callers see roughly today's behavior
    minus the silent-drop-by-duration filter.
    """
    ranked = pick_candidates_for_slot(
        tag_name=tag_name,
        when=when,
        min_days_between_repeats=min_days_between_repeats,
        recent_picks=recent_picks,
        exclude_paths=exclude_paths,
        prog_io=prog_io,
        slot_duration_seconds=slot_duration_seconds,
        station_name=station_name,
    )
    if not ranked:
        return None
    return ranked[0]


def _lookup_entries_batch(paths):
    """Look up many catalog entries from library_entries in ONE query.
    Replaces N individual `_lookup_first_matching_entry` calls — for
    a 100-item Programming pool that's 1 connection + 1 SELECT vs
    100. Returns {path: CatalogEntry} for paths found in the library;
    paths not found are simply absent from the dict (caller falls
    through to the legacy per-station catalog).
    """
    if not paths:
        return {}
    try:
        from krevon.library_io import LibraryIO
        from krevon.db_util import connect_db
        import sqlite3 as _sqlite3
        from krevon.catalog import ShowCatalog
        libio = LibraryIO()
        # Build IN-clause placeholders. Match BOTH path and realpath
        # against every input string (matches _lookup_first's contract).
        placeholders = ",".join("?" * len(paths))
        with connect_db(libio.db_path) as connection:
            connection.row_factory = _sqlite3.Row
            cursor = connection.cursor()
            cursor.execute(
                f"SELECT * FROM library_entries "
                f"WHERE path IN ({placeholders}) OR realpath IN ({placeholders})",
                paths + paths,
            )
            rows = cursor.fetchall()
            cursor.close()
        out = {}
        for row in rows:
            d = dict(row)
            ce = ShowCatalog._library_row_to_catalog_entry(d, {})
            # Index by both keys so the caller's lookup hits regardless
            # of which form the assignment used.
            if d.get("path"):
                out.setdefault(d["path"], ce)
            if d.get("realpath"):
                out.setdefault(d["realpath"], ce)
        return out
    except Exception as e:
        _log.debug("library batch lookup failed (%s); falling through per-row", e)
        return {}


def _lookup_first_matching_entry(catio, path):
    """Find a catalog/library entry by path.

    Programming Overlay v1.5 — universal library is the canonical
    place to look. Try library_entries first; if that misses (or the
    library hasn't been populated yet), fall back to the legacy
    per-station catalog_entries scan.

    Either way we return a CatalogEntry-shaped object so the picker's
    downstream code (duration check, sorting, slot fill) works unchanged.
    """
    # Universal library first — this is the v1.5 source of truth.
    try:
        from krevon.library_io import LibraryIO
        libio = LibraryIO()
        # path can be the library's stored `path` (relative) or the
        # realpath. Try both. We don't have a path-keyed lookup on the
        # library yet, so do a direct cursor query — same shape as the
        # legacy fallback below.
        from krevon.db_util import connect_db
        with connect_db(libio.db_path) as connection:
            import sqlite3 as _sqlite3
            connection.row_factory = _sqlite3.Row
            cursor = connection.cursor()
            cursor.execute(
                "SELECT * FROM library_entries WHERE path = ? OR realpath = ? LIMIT 1",
                (path, path),
            )
            row = cursor.fetchone()
            cursor.close()
        if row:
            from krevon.catalog import ShowCatalog
            # Reuse the same row→CatalogEntry adapter the catalog uses
            # so library-mode + Programming-mode entries are shaped
            # identically. Pass an empty rotation map; the picker tracks
            # rotation via tag_assignments, not station_rotation.
            return ShowCatalog._library_row_to_catalog_entry(dict(row), {})
    except Exception as e:
        _log.debug("library lookup for %s failed (%s); falling through to catalog", path, e)

    # Legacy per-station catalog fallback. Keeps Programming overlays
    # working on web/standard stations that haven't migrated to the
    # library yet.
    from krevon.db_util import connect_db
    with connect_db(catio.db_path) as connection:
        cursor = connection.cursor()
        cursor.execute(
            "SELECT * FROM catalog_entries WHERE path = ? LIMIT 1",
            (path,),
        )
        row = cursor.fetchone()
        cursor.close()
    if not row:
        return None
    from krevon.catalog_entry import CatalogEntry
    return CatalogEntry.from_db_row(row)


def _parse_db_dt(value):
    """SQLite returns timestamps as strings (default adapter) or
    datetime objects (custom adapter). Handle both."""
    if value is None:
        return None
    if isinstance(value, datetime.datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.datetime.fromisoformat(value)
        except Exception:
            return None
    return None
