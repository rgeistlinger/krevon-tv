"""Post-scan cleanup: protect users from stale references after a
library scan removes orphan rows.

Two passes, in order:

  1. Genre sweep — `genres.json` may reference show tags that no
     longer exist in the library (folder renamed / deleted on disk,
     library scanner pruned the rows). This pass removes those stale
     entries from each genre's `shows` list. Genre name + color are
     preserved so the user's grouping intent isn't lost when a folder
     temporarily disappears.

  2. Future-block self-healing — the existing `liquid_blocks` table
     may still have rows pointing at content that the scan just
     pruned. For each future block whose content is no longer in
     the library, look up the slot config that would produce a
     block at that (day, hour) right now, expand any genre, re-pick
     a candidate, and REPLACE the row in-place (preserving id +
     start_time + end_time so neighbors don't shift). Empty pool
     after re-pick → off-air block instead of leaving the orphan.

Currently-airing block is intentionally NOT touched — yanking it
mid-play would force an immediate channel change and confuse the
player. The next iteration after it ends gets fixed.

Override-derived blocks (Programming Overlay v1: rows with
`override_id IS NOT NULL`) are also skipped — they reflect explicit
user intent and shouldn't be silently re-picked. The orphan is
left in place; the user gets a warning surface they can act on.

Triggered from `LibraryScanner.scan()` so every entry point —
hourly LibraryRescanAgent, manual /library/rebuild, migration
runner — gets the same protection.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime
from typing import Any, Dict, List, Optional, Set


_log = logging.getLogger("Krevon.library_post_scan")


def run_post_scan_cleanup(*, relinked: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Run the genre sweep, the rename-driven plan rewrite, and the
    orphan-block repair. Order matters: rewrite first (cheap path
    fix-ups for files that just moved) so orphan-block repair only
    sees the truly-missing content, then genre sweep, then repair.

    `relinked` is the list emitted by `LibraryIO.reconcile_renames`:
    `[{"dbid":..., "old_realpath":..., "new_realpath":...}, ...]`.
    Each entry triggers a search for liquid_blocks whose plan_json
    references the old realpath; matched blocks have their plan_json
    rewritten to point at the new realpath. The block envelope
    (id, start_time, end_time, content_json dbid, sequence_key,
    break_strategy, override_id) is untouched, so the schedule's
    structural decisions and the sequence cursor stay coherent.

    Returns a summary dict with all phases' results.
    """
    summary: Dict[str, Any] = {
        "genre_sweep": {"removed": {}, "errors": []},
        "plan_rewrite": {"blocks_examined": 0, "blocks_rewritten": 0,
                         "paths_replaced": 0, "errors": []},
        "auto_promote": {
            "tags_created": 0,
            "rules_created": 0,
            "skipped_existing": 0,
            "errors": [],
        },
        "block_repair": {
            "examined": 0,
            "orphans": 0,
            "repicked": 0,
            "off_air_fallbacks": 0,
            "skipped_overrides": 0,
            "errors": [],
        },
    }

    # Phase 1: rewrite plan_json paths for renames the scanner just
    # reconciled. This must run BEFORE block_repair so a renamed
    # file's blocks aren't mistaken for orphans.
    if relinked:
        try:
            rw = rebuild_plans_for_relinked_paths(relinked)
            summary["plan_rewrite"] = rw
            if rw["blocks_rewritten"]:
                _log.info(
                    "Plan rewrite: refreshed %d block(s) (%d path(s) replaced) after rename reconciliation",
                    rw["blocks_rewritten"], rw["paths_replaced"],
                )
        except Exception as e:  # noqa: BLE001
            _log.warning("Plan rewrite failed: %s", e)
            summary["plan_rewrite"]["errors"].append(str(e))

    known_tags = _collect_library_tags()

    # Phase 2: auto-promote system tags. After every scan we make
    # sure each `library_folders.derived_tag` has a matching
    # `global_tags` row (is_system=1) and a folder_ref rule pointing
    # back at the folder. This is the same projection the migration
    # tool performs at one-shot commit time, run incrementally so the
    # global_tags table stays in sync with the library as folders are
    # added / discovered. Skipped silently if `global_tags` table
    # doesn't exist (pre-Phase-2 installs / slaves).
    try:
        promo = auto_promote_system_tags()
        summary["auto_promote"] = promo
        if promo["tags_created"] or promo["rules_created"]:
            _log.info(
                "Auto-promote: %d new system tag(s), %d new folder_ref rule(s)",
                promo["tags_created"], promo["rules_created"],
            )
    except Exception as e:  # noqa: BLE001
        _log.warning("Auto-promote failed: %s", e)
        summary["auto_promote"]["errors"].append(str(e))

    # Phase 3: genre sweep
    try:
        from krevon.genres import GenreCatalog
        removed = GenreCatalog.sweep_against_library(known_tags) or {}
        summary["genre_sweep"]["removed"] = removed
        if removed:
            total = sum(len(v) for v in removed.values())
            _log.info(
                "Genre sweep: removed %d stale show entries across %d genre(s)",
                total, len(removed),
            )
    except Exception as e:  # noqa: BLE001
        _log.warning("Genre sweep failed: %s", e)
        summary["genre_sweep"]["errors"].append(str(e))

    # Phase 3: orphan-block repair
    try:
        rep = repair_orphan_blocks()
        summary["block_repair"] = rep
    except Exception as e:  # noqa: BLE001
        _log.warning("Block repair failed: %s", e)
        summary["block_repair"]["errors"].append(str(e))

    return summary


def rebuild_plans_for_relinked_paths(relinked: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Rewrite plan_json in every liquid_block that referenced a
    relinked old realpath, swapping each matched plan entry's `path`
    to the new realpath.

    Same content, same encode, same duration — only the filesystem
    pointer changed. So we don't re-run the plan builder; we just
    map old → new on the literal `path` strings inside plan_json.
    Block envelopes are completely untouched.

    `relinked` shape: `[{"old_realpath":..., "new_realpath":...}, ...]`
    """
    import json
    from krevon.db_util import connect_db
    from krevon.liquid_io import LiquidIO

    out: Dict[str, Any] = {
        "blocks_examined": 0,
        "blocks_rewritten": 0,
        "paths_replaced": 0,
        "errors": [],
    }
    if not relinked:
        return out

    # plan_json stores the relative `path` (`media/...`), so prefer
    # mapping by that. Reconcile output now ships both old/new path
    # (relative) and old/new realpath (absolute); we accept either for
    # back-compat. The relative path is what actually matches.
    rename_map: Dict[str, str] = {}
    for r in relinked:
        old_p = r.get("old_path") or r.get("old_realpath")
        new_p = r.get("new_path") or r.get("new_realpath")
        if old_p and new_p:
            rename_map[old_p] = new_p
        # Also map by realpath defensively, in case any caller passes
        # only realpaths in. The LIKE prefilter and equality check both
        # tolerate the second key being a no-match for any given block.
        if r.get("old_realpath") and r.get("new_realpath") and r.get("old_realpath") not in rename_map:
            rename_map[r["old_realpath"]] = r["new_realpath"]
    if not rename_map:
        return out

    db_path = LiquidIO().db_path
    with connect_db(db_path) as conn:
        cur = conn.cursor()
        # Narrow to blocks whose plan_json mentions ANY of the old
        # paths. SQLite doesn't have ANY-of-the-list out of the box,
        # so we run one prefilter per old path. Each LIKE is an
        # index-less scan but plan_json is small per row and the
        # rename count per scan is bounded.
        candidate_ids: set = set()
        for old in rename_map.keys():
            # Match the path as it appears inside plan_json: json.dumps
            # escapes non-ASCII ('？' -> \uff1f), so a name with an
            # accent or symbol never matched its raw form and the block
            # kept pointing at the old path (MTV's 'What's The Frequency,
            # Kenneth？', 2026-10-01). Try both spellings.
            forms = {old, json.dumps(old)[1:-1]}
            for form in forms:
                cur.execute(
                    "SELECT id FROM liquid_blocks WHERE plan_json LIKE ?",
                    (f"%{form}%",),
                )
                for (bid,) in cur.fetchall():
                    candidate_ids.add(bid)

        if not candidate_ids:
            return out

        out["blocks_examined"] = len(candidate_ids)

        # Fetch + rewrite + write-back. Done one block at a time so a
        # malformed plan_json on one row doesn't take the whole pass
        # down.
        for bid in sorted(candidate_ids):
            try:
                cur.execute("SELECT plan_json FROM liquid_blocks WHERE id = ?", (bid,))
                row = cur.fetchone()
                if not row or not row[0]:
                    continue
                plan = json.loads(row[0])
                if not isinstance(plan, list):
                    continue
                replaced = 0
                for entry in plan:
                    if not isinstance(entry, dict):
                        continue
                    p = entry.get("path")
                    if isinstance(p, str) and p in rename_map:
                        entry["path"] = rename_map[p]
                        replaced += 1
                if replaced:
                    cur.execute(
                        "UPDATE liquid_blocks SET plan_json = ? WHERE id = ?",
                        (json.dumps(plan), bid),
                    )
                    out["blocks_rewritten"] += 1
                    out["paths_replaced"] += replaced
            except Exception as e:  # noqa: BLE001
                out["errors"].append(f"block {bid}: {e}")
        conn.commit()

    return out


# ---------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------


def _collect_library_tags() -> Set[str]:
    """Set of distinct derived_tag values across all library entries.
    Used by the genre sweep to decide which tags are still valid.

    Uses SELECT DISTINCT directly instead of loading every library
    row into memory just to project one column out. Same pattern as
    _collect_library_dbids() below.
    """
    try:
        from krevon.library_io import LibraryIO
        from krevon.db_util import connect_db
        io = LibraryIO()
        with connect_db(io.db_path) as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT DISTINCT derived_tag FROM library_entries "
                "WHERE derived_tag IS NOT NULL AND derived_tag != ''"
            )
            tags = {row[0] for row in cur.fetchall()}
            cur.close()
            return tags
    except Exception as e:  # noqa: BLE001
        _log.warning("Could not collect library tags for sweep: %s", e)
        return set()


def _collect_library_dbids() -> Optional[Set[int]]:
    """Set of all library_entries.id values currently present. A future
    block whose content_json points at a dbid not in this set is an
    orphan and needs re-picking. None when the read fails: an empty set
    there made every upcoming block look orphaned and re-picked them
    all."""
    try:
        from krevon.library_io import LibraryIO
        from krevon.db_util import connect_db
        io = LibraryIO()
        with connect_db(io.db_path) as conn:
            cur = conn.cursor()
            cur.execute("SELECT id FROM library_entries")
            ids = {row[0] for row in cur.fetchall()}
            cur.close()
            return ids
    except Exception as e:  # noqa: BLE001
        _log.warning("Could not collect library dbids: %s", e)
        return None


# ---------------------------------------------------------------------
# Auto-promote system tags
# ---------------------------------------------------------------------


def auto_promote_system_tags() -> Dict[str, Any]:
    """Ensure every `library_folders.derived_tag` has a matching
    `global_tags` row (is_system=1) and a folder_ref rule pointing
    at that folder. Idempotent: existing tags + rules are left alone.

    Mirrors the projection logic in
    `global_tags_migration.dry_run_global_tags_migration` so a fresh
    scan keeps the global_tags table in sync as folders appear /
    disappear, without requiring the operator to re-run the
    migration tool.

    Skipped silently when `global_tags` table doesn't exist (e.g.
    a slave whose DB was never migrated through Phase 2).

    Returns a summary dict with counts of created tags/rules and any
    error strings."""
    out: Dict[str, Any] = {
        "tags_created": 0,
        "rules_created": 0,
        "skipped_existing": 0,
        "errors": [],
    }
    try:
        import sqlite3
        import uuid as _uuid
        from datetime import date as _date
        from krevon.library_io import LibraryIO
        from krevon.db_util import connect_db
    except Exception as e:  # noqa: BLE001
        out["errors"].append(f"import failure: {e}")
        return out

    try:
        io = LibraryIO()
        db_path = io.db_path
    except Exception as e:  # noqa: BLE001
        out["errors"].append(f"could not resolve DB path: {e}")
        return out

    try:
        with connect_db(db_path) as conn:
            conn.row_factory = sqlite3.Row
            cur = conn.cursor()
            # Schema probe — skip silently on pre-Phase-2 DBs.
            cur.execute(
                "SELECT name FROM sqlite_master "
                " WHERE type='table' AND name IN "
                "       ('global_tags','global_tag_membership_rules',"
                "        'library_folders')"
            )
            present = {r["name"] for r in cur.fetchall()}
            required = {"global_tags", "global_tag_membership_rules",
                        "library_folders"}
            if not required.issubset(present):
                cur.close()
                _log.debug(
                    "auto_promote_system_tags: schema not ready (%s) "
                    "— skipping", sorted(required - present),
                )
                return out

            # Folders we'd promote: pick the row with the most
            # entries per derived_tag (matches migration projection).
            cur.execute("""
                SELECT lf.id, lf.derived_tag,
                       (SELECT COUNT(*) FROM library_entries
                         WHERE folder_id = lf.id) AS n
                  FROM library_folders lf
                 WHERE lf.derived_tag IS NOT NULL
                   AND lf.derived_tag != ''
                 ORDER BY lf.derived_tag, n DESC
            """)
            folder_by_dt: Dict[str, str] = {}
            for r in cur.fetchall():
                dt = r["derived_tag"]
                if dt not in folder_by_dt:
                    folder_by_dt[dt] = r["id"]

            if not folder_by_dt:
                cur.close()
                return out

            # Existing tags by name (any scope).
            cur.execute(
                "SELECT id, name, is_system FROM global_tags"
            )
            tag_id_by_name: Dict[str, str] = {}
            is_system_by_name: Dict[str, bool] = {}
            for r in cur.fetchall():
                tag_id_by_name[r["name"]] = r["id"]
                is_system_by_name[r["name"]] = bool(r["is_system"])

            # Existing folder_ref rules (so we don't re-insert).
            cur.execute(
                "SELECT tag_id, ref_value "
                "  FROM global_tag_membership_rules "
                " WHERE rule_type = 'folder_ref'"
            )
            existing_folder_refs: Set[tuple] = {
                (r["tag_id"], r["ref_value"]) for r in cur.fetchall()
            }

            today = _date.today().isoformat()

            for dt, folder_id in folder_by_dt.items():
                tag_id = tag_id_by_name.get(dt)
                if tag_id is None:
                    # No tag yet — create a system tag.
                    tag_id = str(_uuid.uuid4())
                    cur.execute(
                        "INSERT INTO global_tags "
                        "  (id, name, description, color, is_system, "
                        "   is_genre, station_name) "
                        "VALUES (?, ?, ?, '#808080', 1, 0, NULL)",
                        (tag_id, dt,
                         f"Auto-promoted from library scan on {today}."),
                    )
                    out["tags_created"] += 1
                    tag_id_by_name[dt] = tag_id
                    is_system_by_name[dt] = True
                elif not is_system_by_name.get(dt, False):
                    # A non-system tag (legacy or user-created)
                    # already exists with this name — leave it alone
                    # and skip folder_ref attachment so we don't
                    # silently mutate user intent. Migration
                    # projection skips folder_ref for these too.
                    out["skipped_existing"] += 1
                    continue

                # Ensure folder_ref rule exists.
                if (tag_id, folder_id) in existing_folder_refs:
                    out["skipped_existing"] += 1
                    continue
                cur.execute(
                    "INSERT INTO global_tag_membership_rules "
                    "  (id, tag_id, rule_type, ref_value) "
                    "VALUES (?, ?, 'folder_ref', ?)",
                    (str(_uuid.uuid4()), tag_id, folder_id),
                )
                out["rules_created"] += 1
                existing_folder_refs.add((tag_id, folder_id))

            cur.close()
            conn.commit()
    except Exception as e:  # noqa: BLE001
        out["errors"].append(f"transaction failed: {e}")
        _log.warning("auto_promote_system_tags transaction failed: %s", e)
    return out


# ---------------------------------------------------------------------
# Block repair
# ---------------------------------------------------------------------


def repair_orphan_blocks(*, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Walk every uses_library station's future blocks; for each
    orphan, re-pick using the slot config that applies at the block's
    start_time. Off-air fallback when re-pick yields no candidate.

    Returns counters describing what was done.
    """
    from krevon.station_manager import StationManager
    from krevon.db_util import connect_db
    from krevon.liquid_io import LiquidIO
    from krevon.liquid_blocks import LiquidBlock, LiquidOffAirBlock
    from krevon.catalog import ShowCatalog
    from krevon.slot_reader import SlotReader
    from krevon.genres import GenreCatalog
    from krevon.slot_fill_helper import fill_slot as _fill_slot
    import json
    import random as _random

    if now is None:
        now = datetime.now()

    out = {
        "examined": 0,
        "orphans": 0,
        "repicked": 0,
        "off_air_fallbacks": 0,
        "skipped_overrides": 0,
        "skipped_currently_airing": 0,
        "skipped_no_slot_config": 0,
        "errors": [],
    }

    valid_dbids = _collect_library_dbids()
    if valid_dbids is None:
        # Can't tell which files exist: repairing now would re-pick
        # every upcoming block. The next scan tries again.
        out["errors"].append("library ids unreadable — repair skipped")
        return out

    sm = StationManager()
    library_stations = [s for s in sm.stations if s.get("uses_library")]
    if not library_stations:
        _log.debug("repair_orphan_blocks: no uses_library stations — skipping")
        return out

    liquid_io = LiquidIO()

    for station_conf in library_stations:
        station_name = station_conf["network_name"]

        # Load future blocks for this station via direct DB query so
        # we can act on raw rows + content_json without instantiating
        # objects we'd then have to mutate.
        with connect_db(liquid_io.db_path) as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT id, start_time, end_time, content_json, override_id "
                "FROM liquid_blocks "
                "WHERE station = ? AND start_time > ? "
                "ORDER BY start_time",
                (station_name, now.isoformat()),
            )
            future_rows = cur.fetchall()
            cur.close()

        if not future_rows:
            continue

        # Lazy-construct the catalog (and a per-station gen_seq_cursors
        # dict for sequence-aware re-picks) only when we have at least
        # one orphan to repair — saves work on the common all-clean case.
        # 2026-05-11: was previously a LiquidSchedule instance; refactored
        # to use the slot_fill_helper module directly so the V1 scheduler
        # can be deleted (Phase D of V1 retirement).
        station_catalog = None
        gen_seq_cursors: dict = {}

        for row in future_rows:
            out["examined"] += 1
            block_id, start_iso, end_iso, content_json, override_id = row
            try:
                start_time = datetime.fromisoformat(start_iso)
                end_time = datetime.fromisoformat(end_iso)
            except Exception as e:  # noqa: BLE001
                out["errors"].append(f"{station_name}#{block_id}: bad timestamps: {e}")
                continue

            # Skip the currently-airing block (start_time crossed but
            # end_time not yet). The future-only WHERE should already
            # exclude this, but defensive.
            if start_time <= now < end_time:
                out["skipped_currently_airing"] += 1
                continue

            # Skip override blocks — those reflect explicit user intent.
            if override_id is not None:
                # Still check: if the override target is missing, log
                # so the user knows. But don't auto-replace.
                if not _content_dbids_resolve(content_json, valid_dbids):
                    # Library Health lists it ("upcoming block plays a
                    # missing file") and the next regen re-picks it; a
                    # WARNING here repeated every few minutes until then
                    # (Toon TV 10-09 after a retire, 2026-10-04).
                    _log.info(
                        "Override block %s on %s at %s references missing content "
                        "(override_id=%s) — leaving in place until a regen re-picks it",
                        block_id, station_name, start_iso, override_id,
                    )
                    out["skipped_overrides"] += 1
                continue

            # Is the block's content still present?
            if _content_dbids_resolve(content_json, valid_dbids):
                continue  # not an orphan
            out["orphans"] += 1

            # Look up the slot config for this (day, hour). Use the
            # CURRENT station config — if the user has changed slots
            # since, we re-pick reflecting their current intent.
            slot = SlotReader.get_slot(station_conf, start_time)
            if not slot:
                # No slot configured for this hour now → off-air
                out["skipped_no_slot_config"] += 1
                _log.info(
                    "Block %s on %s at %s: no slot config covers this hour anymore; "
                    "leaving as orphan (will play off-air at runtime)",
                    block_id, station_name, start_iso,
                )
                continue

            tag_str = SlotReader.get_tag_from_slot(slot, start_time)
            # Genre expansion — same logic as liquid_schedule's main
            # generation path. Picks a random show from the genre's pool.
            if tag_str is not None and GenreCatalog.is_genre(tag_str):
                pool = GenreCatalog.shows_in(tag_str)
                if pool:
                    tag_str = _random.choice(pool)
                else:
                    tag_str = None  # empty genre → fall through to off-air

            # Build catalog on-demand
            if station_catalog is None:
                try:
                    station_catalog = ShowCatalog(station_conf)
                except Exception as e:  # noqa: BLE001
                    out["errors"].append(
                        f"{station_name}: could not build ShowCatalog: {e}"
                    )
                    break  # next station

            new_block = None
            if tag_str:
                # Use slot_fill_helper.fill_slot — it builds break_info
                # internally so the resulting block has all the
                # attributes (start_bump/end_bump/etc) that make_plan
                # requires. Same picker policy V1's _fill used.
                try:
                    new_block, _next_mark = _fill_slot(
                        station_conf, station_catalog, slot, tag_str,
                        start_time, gen_seq_cursors,
                    )
                except Exception as e:  # noqa: BLE001
                    new_block = None
                    _log.debug(
                        "fill_slot failed for tag=%s on %s at %s: %s",
                        tag_str, station_name, start_time, e,
                    )
                if new_block is not None:
                    # fill_slot computes its own end_time from the
                    # candidate duration; we want to preserve the
                    # original block's end_time so neighbors don't
                    # shift. Override.
                    new_block.end_time = end_time
                    new_block.liquid_type = "LiquidBlock"

            if new_block is None:
                # Off-air fallback. Pull the station's off_air content
                # via the catalog helper (matches the main scheduler's
                # behavior when a slot has no candidate).
                offair_content = None
                try:
                    offair_content = station_catalog.get_offair()
                except Exception:
                    offair_content = None
                if offair_content is None:
                    out["errors"].append(
                        f"{station_name}#{block_id}: no off-air content configured; "
                        f"leaving orphan in place"
                    )
                    continue
                new_block = LiquidOffAirBlock(
                    offair_content, start_time, end_time, "Offair",
                )
                new_block.liquid_type = "LiquidOffAirBlock"
                out["off_air_fallbacks"] += 1
            else:
                out["repicked"] += 1

            # Build the plan + write back. We have to do this manually
            # rather than calling put_liquid_blocks because we want to
            # preserve the existing row id (the put method does INSERT
            # OR REPLACE keyed on station+start_time, which works, but
            # we also want override_id preserved as NULL since this is
            # a re-pick not an override).
            try:
                new_block.make_plan(station_catalog)
            except Exception as e:  # noqa: BLE001
                out["errors"].append(
                    f"{station_name}#{block_id}: make_plan failed: {e}"
                )
                continue

            # Persist. The liquid_io startup migration added a
            # UNIQUE(station, start_time) index, so put_liquid_blocks'
            # INSERT OR REPLACE now naturally overwrites the orphan
            # row — no explicit DELETE needed. (Before that fix, a
            # missing UNIQUE meant INSERT OR REPLACE keyed only on id
            # and orphans accumulated as dupes every hour.)
            try:
                liquid_io.put_liquid_blocks(station_name, [new_block])
                _log.info(
                    "Repaired orphan block on %s at %s → %s",
                    station_name, start_iso,
                    "off-air" if isinstance(new_block, LiquidOffAirBlock) else (new_block.title or "?"),
                )
            except Exception as e:  # noqa: BLE001
                out["errors"].append(
                    f"{station_name}#{block_id}: persist failed: {e}"
                )

    if out["repicked"] or out["off_air_fallbacks"]:
        # Force LiquidManager to re-read its in-memory schedule cache
        # so guides + now-showing pick up the changes immediately.
        try:
            from krevon.liquid_manager import LiquidManager
            LiquidManager().reload_schedules()
        except Exception as e:  # noqa: BLE001
            _log.warning("Block repair: LiquidManager reload failed: %s", e)
        _log.info(
            "Block repair complete: examined=%d orphans=%d repicked=%d offair=%d "
            "skipped_overrides=%d errors=%d",
            out["examined"], out["orphans"], out["repicked"],
            out["off_air_fallbacks"], out["skipped_overrides"],
            len(out["errors"]),
        )

    return out


def _content_dbids_resolve(content_json_str: Optional[str],
                            valid_dbids: Set[int]) -> bool:
    """Return True iff every dbid encoded in content_json is present
    in `valid_dbids`. Empty / None content_json is considered resolvable
    (off-air blocks have no content but aren't orphans). A list-shaped
    content_json (clip blocks) requires ALL ids present."""
    if not content_json_str:
        return True
    try:
        import json
        decoded = json.loads(content_json_str)
    except Exception:
        return True  # malformed; leave alone — not our job
    if isinstance(decoded, list):
        return all(int(d) in valid_dbids for d in decoded)
    try:
        return int(decoded) in valid_dbids
    except (TypeError, ValueError):
        return True
