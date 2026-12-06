"""Phase 3a/3b — Global Tags migration: dry-run + commit machinery.

Phase 3b SCOPE (TRIMMED 2026-05-10 after first rehearsal exposed
that day_block/tag_metadata are read in ~7 call sites that still
expect legacy name-keyed strings — V2 scheduler regen broke):

  Phase 3b writes ONLY:
    * `global_tags` rows
    * `global_tag_membership_rules` rows

  Phase 3b NO LONGER does:
    * day_block JSON rewrites (legacy name strings stay in confs)
    * `station_slot_overrides.source_ref` UPDATEs
    * sequence-bound verification gate (informational only — no
      runtime impact since no rewrites happen)

  Day_block + tag_metadata + call-site refactor moves to a future
  Phase 3.5. Until then, runtime keeps reading legacy strings; the
  new global_tags rows shadow-exist in the DB and are exercisable
  via the Tags page UI without touching scheduler paths.

The dry-run still PROJECTS day_block_rewrites and override_rewrites
because they're useful as informational output (operator can see
what Phase 3.5 will eventually rewrite). They no longer block
commit.

Reads:
  - Legacy `tags` (Programming Overlay): name-PK custom tag pools.
  - Legacy `tag_assignments`: (item_path, tag_name) static mappings.
  - `library_entries`: distinct `derived_tag` values + entries
    grouped by derived_tag, plus uuid + folder_id stamped by Phase 1.
  - `library_folders`: derived_tag → folder UUID mapping.
  - Each station's day_block JSON: every slot that has a `tags` key.
  - `station_slot_overrides`: source_ref strings (legacy form).

Computes (without writing):
  - tags_to_create: rows that would land in `global_tags`
      * One per legacy `tags` row.
      * One system tag (is_system=1, gray, dated description per Q2)
        per distinct `derived_tag` not already covered by a legacy
        `tags` row.
      * Genres NOT migrated (decision 2026-05-10 §13.6).
  - rules_to_create: rows that would land in `global_tag_membership_rules`
      * static_item rule from each tag_assignments row (ref_value =
        library_entries.uuid; integer-id fallback if uuid is NULL).
      * folder_ref rule from each system tag, pointing at the
        library_folders.id whose derived_tag matches.
  - day_block_rewrites: per station, per cell, the "from string" →
    "to UUID" mapping.
  - override_rewrites: per override row, source_ref string → UUID.
  - unresolved_*: any reference that doesn't map to a tag — these
    are the actionable blockers in the report.
  - sequence_cells: for every day_block cell that has BOTH `sequence`
    and `tags`, verify the post-migration resolved content set
    equals the pre-migration `library_entries WHERE derived_tag = X`
    set. ANY mismatch sets abort_flag.

Returns a structured `MigrationReport`. Caller (CLI / REST endpoint)
serializes to JSON for inspection.

After multiple v2test rehearsals with `abort_flag=False` and zero
`unresolved_*` rows, Phase 3b takes the same projection and
commits it inside a transaction with snapshot-and-rollback.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import datetime, date
from typing import Any, Dict, List, Optional, Set, Tuple

from krevon.db_util import connect_db


_log = logging.getLogger("Krevon.global_tags_migration")

DEFAULT_SYSTEM_TAG_COLOR = "#808080"  # locked Q2

# Day-of-week keys we walk in station_conf JSON to find day_block cells.
_DOW_KEYS = ("monday", "tuesday", "wednesday", "thursday",
             "friday", "saturday", "sunday")


# Deterministic namespace for rule IDs. Using uuid5(namespace, key)
# means the SAME projected rule gets the SAME `proposed_id` on every
# dry-run — necessary so tooling that captures a proposed_id from a
# dry-run report can still look it up after commit. Without this, the
# dry-run reports were minted with `uuid.uuid4()` and drifted on every
# invocation; the commit ON CONFLICT clause kept the table clean but
# the report-side id was a lie. (Code review 2026-05-13 P0 #3.)
_RULE_ID_NAMESPACE = uuid.UUID("4b6c1d1c-2c8d-49b9-9ce0-1f1f5a3b0e02")


def _stable_rule_id(tag_id: str, rule_type: str, ref_value: str) -> str:
    """Deterministic uuid5 id for a projected rule. Mirrors the
    (tag_id, rule_type, ref_value) UNIQUE index used by the commit
    ON CONFLICT clause — same canonical key in both places."""
    canonical = f"{tag_id}|{rule_type}|{ref_value}"
    return str(uuid.uuid5(_RULE_ID_NAMESPACE, canonical))


@dataclass
class ProjectedTag:
    """A row that would land in global_tags during commit."""
    proposed_id: str            # UUID we'd mint
    name: str
    description: Optional[str]
    color: Optional[str]
    is_system: bool
    station_name: Optional[str]
    source: str                 # "legacy_tags" | "system_from_derived_tag"


@dataclass
class ProjectedRule:
    """A row that would land in global_tag_membership_rules."""
    proposed_id: str
    tag_id: str                 # the projected_id of the parent tag
    tag_name: str               # for human readability in the report
    rule_type: str              # "static_item" | "folder_ref"
    ref_value: str
    notes: Optional[str] = None


@dataclass
class MigrationReport:
    """Structured dry-run output. JSON-serializable."""
    generated_at: str = ""
    abort_flag: bool = False
    blockers: List[str] = field(default_factory=list)
    # Subset of blockers that prevent the TRIMMED Phase 3b commit
    # (tags + rules only). day_block/override/sequence concerns are
    # informational since Phase 3b no longer rewrites those.
    commit_blockers: List[str] = field(default_factory=list)
    commit_safe: bool = False

    # Projection
    tags_to_create: List[ProjectedTag] = field(default_factory=list)
    rules_to_create: List[ProjectedRule] = field(default_factory=list)
    day_block_rewrites: List[Dict[str, Any]] = field(default_factory=list)
    override_rewrites: List[Dict[str, Any]] = field(default_factory=list)

    # Unresolved (actionable)
    unresolved_day_block_strings: List[Dict[str, Any]] = field(default_factory=list)
    unresolved_override_strings: List[Dict[str, Any]] = field(default_factory=list)

    # Verification gate
    sequence_cells_checked: int = 0
    sequence_cells_passed: int = 0
    sequence_cells_mismatched: List[Dict[str, Any]] = field(default_factory=list)
    sequence_cells_unverifiable: List[Dict[str, Any]] = field(default_factory=list)

    # Counts (cheap to compute, useful at a glance)
    counts: Dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        def _t(t: ProjectedTag) -> Dict[str, Any]:
            return {
                "proposed_id": t.proposed_id, "name": t.name,
                "description": t.description, "color": t.color,
                "is_system": t.is_system, "station_name": t.station_name,
                "source": t.source,
            }
        def _r(r: ProjectedRule) -> Dict[str, Any]:
            return {
                "proposed_id": r.proposed_id, "tag_id": r.tag_id,
                "tag_name": r.tag_name, "rule_type": r.rule_type,
                "ref_value": r.ref_value, "notes": r.notes,
            }
        return {
            "generated_at": self.generated_at,
            "abort_flag": self.abort_flag,
            "blockers": self.blockers,
            "commit_blockers": self.commit_blockers,
            "commit_safe": self.commit_safe,
            "counts": self.counts,
            "tags_to_create": [_t(t) for t in self.tags_to_create],
            "rules_to_create": [_r(r) for r in self.rules_to_create],
            "day_block_rewrites": self.day_block_rewrites,
            "override_rewrites": self.override_rewrites,
            "unresolved_day_block_strings": self.unresolved_day_block_strings,
            "unresolved_override_strings": self.unresolved_override_strings,
            "sequence_cells_checked": self.sequence_cells_checked,
            "sequence_cells_passed": self.sequence_cells_passed,
            "sequence_cells_mismatched": self.sequence_cells_mismatched,
            "sequence_cells_unverifiable": self.sequence_cells_unverifiable,
        }


# ----------------------------------------------------------------------
# Core dry-run
# ----------------------------------------------------------------------


def dry_run_global_tags_migration(*,
                                   db_path: Optional[str] = None,
                                   confs_dir: Optional[str] = None,
                                   ) -> MigrationReport:
    """Compute what the global tags migration would do, without writing.

    `db_path` and `confs_dir` default to the live install paths. Pass
    overrides for tests / out-of-process invocation.
    """
    if db_path is None:
        from krevon.station_manager import StationManager
        db_path = StationManager().server_conf["db_path"]
    if confs_dir is None:
        confs_dir = "confs"  # relative to /app workdir

    rep = MigrationReport()
    rep.generated_at = datetime.utcnow().isoformat(timespec="seconds")

    # ---- Read inputs ----
    legacy_tags = _read_legacy_tags(db_path)
    legacy_assignments = _read_legacy_tag_assignments(db_path)
    derived_tags_in_use, entries_by_derived_tag = _read_derived_tag_index(db_path)
    folders_by_derived_tag = _read_folders_by_derived_tag(db_path)
    station_confs = _read_station_confs(confs_dir)
    overrides = _read_overrides(db_path)
    entry_uuid_by_path = _read_entry_uuid_by_path(db_path)
    entry_uuid_by_id = _read_entry_uuid_by_id(db_path)
    legacy_genres = _read_legacy_genres(confs_dir)

    rep.counts.update({
        "legacy_tags_count": len(legacy_tags),
        "legacy_tag_assignments_count": len(legacy_assignments),
        "distinct_derived_tags_in_entries": len(derived_tags_in_use),
        "library_folders_with_derived_tag": len(folders_by_derived_tag),
        "stations_loaded": len(station_confs),
        "overrides_count": len(overrides),
        "legacy_genres_count": len(legacy_genres),
    })

    # ---- Project tags ----
    today = date.today().isoformat()

    # Idempotency: if `global_tags` already has rows from a prior
    # commit, RE-USE those UUIDs. Without this, dry_run would mint
    # fresh UUIDs every call and Phase 3.5's rewrite would push
    # never-seen UUIDs into day_block — orphaning every block. The
    # bug we hit on the 2026-05-10 Phase 3.5 rehearsal: schedules
    # generated cleanly but every cell fell off-air because day_block
    # UUIDs didn't resolve to any global_tags row.
    existing_by_name: Dict[str, str] = _read_existing_global_tag_ids(db_path)

    def _mint_or_reuse(name: str) -> str:
        return existing_by_name.get(name) or str(uuid.uuid4())

    legacy_tag_ids: Dict[str, str] = {}  # legacy name → projected uuid
    for lt in legacy_tags:
        pid = _mint_or_reuse(lt["name"])
        legacy_tag_ids[lt["name"]] = pid
        rep.tags_to_create.append(ProjectedTag(
            proposed_id=pid,
            name=lt["name"],
            description=lt.get("description"),
            color=lt.get("color"),
            is_system=False,
            station_name=None,
            source="legacy_tags",
        ))

    # System tags from derived_tag values not already covered by a legacy tag.
    legacy_names = set(legacy_tag_ids.keys())
    system_tag_ids: Dict[str, str] = {}  # derived_tag → projected uuid
    for dt in sorted(derived_tags_in_use):
        if dt in legacy_names:
            continue  # legacy tag with the same name already covers it
        pid = _mint_or_reuse(dt)
        system_tag_ids[dt] = pid
        rep.tags_to_create.append(ProjectedTag(
            proposed_id=pid,
            name=dt,
            description=f"Auto-generated during global tags migration on {today}.",
            color=DEFAULT_SYSTEM_TAG_COLOR,
            is_system=True,
            station_name=None,
            source="system_from_derived_tag",
        ))

    # Genre tags from confs/genres.json (Path D3 — genres become
    # is_genre=1 tags in global_tags; Genres page UX is preserved by
    # rewriting its backend in Phase 3b to read/write global_tags).
    # Each genre tag composes via tag_ref rules pointing at the
    # corresponding system tag for each show. Resolution chains:
    #   genre → tag_ref → system_tag(show) → folder_ref → entries.
    genre_tag_ids: Dict[str, str] = {}  # genre_name → projected uuid
    # Case-insensitive set of already-projected genre names so we
    # also catch "Crime" vs "crime" within the genres input itself.
    # The legacy tables' default-collation UNIQUE indexes won't reject
    # these, but searches/lookups use NOCASE and would alias them.
    # (Code review 2026-05-13 P2 #14.)
    seen_genre_names_lower: set[str] = set()
    for genre_name, genre_data in legacy_genres.items():
        if genre_name in legacy_names or genre_name in system_tag_ids:
            # Name collision with a non-genre tag. Surface as blocker —
            # operator must rename the legacy tag or the genre. Should
            # be very rare in practice.
            rep.blockers.append(
                f"genre name {genre_name!r} collides with an existing "
                f"legacy tag or derived_tag. Rename one before "
                f"migrating."
            )
            continue
        if genre_name.lower() in seen_genre_names_lower:
            rep.blockers.append(
                f"genre name {genre_name!r} differs from another "
                f"genre only by case — NOCASE lookups would alias "
                f"them silently. Rename one before migrating."
            )
            continue
        seen_genre_names_lower.add(genre_name.lower())
        pid = _mint_or_reuse(genre_name)
        genre_tag_ids[genre_name] = pid
        rep.tags_to_create.append(ProjectedTag(
            proposed_id=pid,
            name=genre_name,
            description="Migrated from confs/genres.json (Phase 3b — Genres page rewrite to read/write global_tags).",
            color=genre_data.get("color"),
            is_system=False,
            station_name=None,
            source="genres_json",
        ))

    # Cross-cutting: name → projected tag uuid for downstream lookups.
    name_to_tag_id: Dict[str, str] = {}
    name_to_tag_id.update(legacy_tag_ids)
    name_to_tag_id.update(system_tag_ids)
    name_to_tag_id.update(genre_tag_ids)

    # ---- Project rules ----
    # static_item rules from tag_assignments.
    for asg in legacy_assignments:
        tag_name = asg["tag_name"]
        item_path = asg["item_path"]
        parent_tag_id = legacy_tag_ids.get(tag_name)
        if parent_tag_id is None:
            # Skip orphan assignments (legacy tag missing from `tags`
            # but referenced by an assignment). Surface as a blocker.
            rep.blockers.append(
                f"tag_assignments: orphan row references missing legacy "
                f"tag {tag_name!r} (item_path={item_path!r})"
            )
            continue
        # Prefer entry uuid; fall back to integer-id-as-text if uuid
        # missing (defense in depth — should never trigger after
        # Phase 1.5).
        ref_value = entry_uuid_by_path.get(item_path)
        notes = None
        if ref_value is None:
            # Attempt integer-id lookup as a last resort. We don't
            # have a path → id map handy in this pass, so leave
            # ref_value empty and surface as unresolved.
            rep.blockers.append(
                f"tag_assignments: item_path {item_path!r} has no "
                f"library_entries.uuid match; assignment to {tag_name!r} "
                f"would be skipped."
            )
            continue
        rep.rules_to_create.append(ProjectedRule(
            proposed_id=_stable_rule_id(parent_tag_id, "static_item", ref_value),
            tag_id=parent_tag_id,
            tag_name=tag_name,
            rule_type="static_item",
            ref_value=ref_value,
            notes=notes,
        ))

    # tag_ref rules from genres → system tags (one per show in
    # confs/genres.json's `shows` list). Show names there are
    # derived_tag values, so they correspond directly to system tags
    # we've already projected (or to legacy tags if the operator
    # happened to create a Programming Overlay tag with the same
    # name as a show's derived_tag — rare but supported).
    for genre_name, genre_data in legacy_genres.items():
        gid = genre_tag_ids.get(genre_name)
        if gid is None:
            continue  # collision-skipped above
        for show_name in genre_data.get("shows") or []:
            target_id = name_to_tag_id.get(show_name)
            if target_id is None:
                rep.blockers.append(
                    f"genre {genre_name!r} references show {show_name!r} "
                    f"that has no projected tag (no legacy tag, no "
                    f"derived_tag in library_entries). The genre tag "
                    f"would be created but this show won't be a member."
                )
                continue
            rep.rules_to_create.append(ProjectedRule(
                proposed_id=_stable_rule_id(gid, "tag_ref", target_id),
                tag_id=gid,
                tag_name=genre_name,
                rule_type="tag_ref",
                ref_value=target_id,
                notes=f"genre membership: {show_name}",
            ))

    # folder_ref rules: one per system tag, pointing at the
    # library_folders row whose derived_tag matches.
    for dt, sys_tag_id in system_tag_ids.items():
        folder_id = folders_by_derived_tag.get(dt)
        if folder_id is None:
            # Some derived_tags may not have a library_folders row
            # — typically because the entries are at a category root
            # with no immediate-subfolder convention (Phase 1.7
            # category roots cover Movies/Commercials/etc. but not
            # arbitrary uncovered cases). Surface as a blocker.
            rep.blockers.append(
                f"derived_tag {dt!r} has entries but no library_folders "
                f"row — system tag would be created but its folder_ref "
                f"rule cannot be projected. Re-scan should populate "
                f"the folder; check Phase 1 backfill."
            )
            continue
        rep.rules_to_create.append(ProjectedRule(
            proposed_id=_stable_rule_id(sys_tag_id, "folder_ref", folder_id),
            tag_id=sys_tag_id,
            tag_name=dt,
            rule_type="folder_ref",
            ref_value=folder_id,
            notes="auto-promoted from derived_tag",
        ))

    # ---- Project day_block rewrites ----
    for station_name, conf in station_confs.items():
        for dow in _DOW_KEYS:
            day = conf.get(dow)
            if not isinstance(day, dict):
                continue
            for slot_key, slot in day.items():
                if not isinstance(slot, dict):
                    continue
                tag_str = slot.get("tags")
                if not tag_str or not isinstance(tag_str, str):
                    continue
                projected = name_to_tag_id.get(tag_str)
                if projected is None:
                    rep.unresolved_day_block_strings.append({
                        "station": station_name,
                        "day": dow,
                        "slot": slot_key,
                        "tag_string": tag_str,
                        "had_sequence": bool(slot.get("sequence")),
                    })
                else:
                    rep.day_block_rewrites.append({
                        "station": station_name,
                        "day": dow,
                        "slot": slot_key,
                        "from": tag_str,
                        "to": projected,
                        "had_sequence": bool(slot.get("sequence")),
                    })

    # ---- Project override rewrites ----
    for ov in overrides:
        sref = ov.get("source_ref")
        if sref is None:
            continue
        projected = name_to_tag_id.get(sref)
        if projected is None:
            rep.unresolved_override_strings.append({
                "override_id": ov.get("id"),
                "station": ov.get("station_name"),
                "source_ref": sref,
                "label": ov.get("label"),
            })
        else:
            rep.override_rewrites.append({
                "override_id": ov.get("id"),
                "station": ov.get("station_name"),
                "from": sref,
                "to": projected,
                "label": ov.get("label"),
            })

    # ---- Verification gate: sequence-bound cells ----
    # For every day_block cell with BOTH sequence AND tags, the
    # post-migration resolved content SET must equal the pre-migration
    # `library_entries WHERE derived_tag = <legacy_string>` set.
    # Order doesn't matter here — sequences sort by season+episode at
    # cursor-walk time, not at resolution time.
    for rewrite in rep.day_block_rewrites:
        if not rewrite["had_sequence"]:
            continue
        rep.sequence_cells_checked += 1
        legacy_string = rewrite["from"]
        projected_uuid = rewrite["to"]

        # Pre-migration: library_entries.uuid set for derived_tag
        pre_set = {e["uuid"] for e in entries_by_derived_tag.get(legacy_string, []) if e.get("uuid")}
        if not pre_set:
            rep.sequence_cells_unverifiable.append({
                "station": rewrite["station"],
                "day": rewrite["day"],
                "slot": rewrite["slot"],
                "legacy_string": legacy_string,
                "reason": "no entries with this derived_tag — cell would be empty pre-migration too",
            })
            continue

        # Post-migration: simulate tag resolution against projection.
        post_set = _simulate_tag_resolution(
            projected_uuid,
            tags=rep.tags_to_create,
            rules=rep.rules_to_create,
            db_path=db_path,
            entry_uuid_by_id=entry_uuid_by_id,
        )

        if pre_set == post_set:
            rep.sequence_cells_passed += 1
        else:
            missing_in_post = sorted(pre_set - post_set)
            extra_in_post = sorted(post_set - pre_set)
            rep.sequence_cells_mismatched.append({
                "station": rewrite["station"],
                "day": rewrite["day"],
                "slot": rewrite["slot"],
                "legacy_string": legacy_string,
                "projected_uuid": projected_uuid,
                "pre_count": len(pre_set),
                "post_count": len(post_set),
                "missing_in_post_count": len(missing_in_post),
                "extra_in_post_count": len(extra_in_post),
                "missing_sample": missing_in_post[:5],
                "extra_sample": extra_in_post[:5],
            })

    # ---- Set abort flag if any blocker / mismatch ----
    # NOTE: these contribute to `abort_flag` (informational) but are
    # NOT commit-blocking in trimmed Phase 3b — we no longer rewrite
    # day_block JSON or override source_ref strings. They're surfaced
    # so operators see what Phase 3.5 will eventually rewrite.
    if rep.sequence_cells_mismatched:
        rep.blockers.append(
            f"[informational] {len(rep.sequence_cells_mismatched)} "
            f"sequence-bound cell(s) would resolve to different content "
            f"under projected rules. Phase 3.5 will rewrite day_block; "
            f"fix rule projection before that runs."
        )
    if rep.unresolved_day_block_strings:
        rep.blockers.append(
            f"[informational] {len(rep.unresolved_day_block_strings)} "
            f"day_block cell(s) reference tag strings with no projected "
            f"tag. Phase 3.5 will need these resolved before rewriting."
        )
    if rep.unresolved_override_strings:
        rep.blockers.append(
            f"[informational] {len(rep.unresolved_override_strings)} "
            f"override(s) reference source_ref strings with no projected "
            f"tag. Phase 3.5 will need these resolved before rewriting."
        )
    rep.abort_flag = bool(rep.blockers)

    # commit_blockers is the strict subset that would cause the trimmed
    # Phase 3b commit (tags + rules only) to fail. The projection logic
    # above already skips name collisions and orphan rules, so the
    # tag/rule writes are always self-consistent — commit_blockers
    # stays empty unless we discover a class of issue that warrants
    # gating in the future.
    rep.commit_blockers = []
    rep.commit_safe = not rep.commit_blockers

    # Final counts
    rep.counts.update({
        "tags_to_create": len(rep.tags_to_create),
        "rules_to_create": len(rep.rules_to_create),
        "day_block_rewrites": len(rep.day_block_rewrites),
        "override_rewrites": len(rep.override_rewrites),
        "unresolved_day_block_strings": len(rep.unresolved_day_block_strings),
        "unresolved_override_strings": len(rep.unresolved_override_strings),
        "sequence_cells_checked": rep.sequence_cells_checked,
        "sequence_cells_passed": rep.sequence_cells_passed,
        "sequence_cells_mismatched": len(rep.sequence_cells_mismatched),
        "sequence_cells_unverifiable": len(rep.sequence_cells_unverifiable),
        "blockers": len(rep.blockers),
        "commit_blockers": len(rep.commit_blockers),
        "commit_safe": int(rep.commit_safe),
    })
    return rep


# ----------------------------------------------------------------------
# Read helpers
# ----------------------------------------------------------------------


def _read_existing_global_tag_ids(db_path: str) -> Dict[str, str]:
    """Snapshot of every global_tags row already in the DB, keyed by
    name → id. Empty dict on first commit (table doesn't exist or is
    empty); populated on subsequent runs so dry_run re-uses the same
    UUIDs the prior commit wrote. Idempotency guard for Phase 3.5's
    rewrite — the day_block.tags strings get rewritten to UUIDs that
    actually exist in global_tags.

    For station-scoped tags (station_name IS NOT NULL), name is
    namespaced as `<station_name>::<name>` to keep the map a flat
    string→string. The migration projection only ever creates
    global-scoped tags, so the station-scoped entries here are
    consulted only when an operator pre-created a tag matching a
    derived_tag name."""
    out: Dict[str, str] = {}
    try:
        with connect_db(db_path) as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT name FROM sqlite_master "
                " WHERE type='table' AND name='global_tags'"
            )
            if cur.fetchone() is None:
                cur.close()
                return out
            cur.execute(
                "SELECT id, name, station_name FROM global_tags"
            )
            for tid, name, station in cur.fetchall():
                if station:
                    continue  # only consider global-scope rows
                # First-write-wins (UNIQUE index on global-scope name
                # means there can't be more than one anyway).
                out.setdefault(name, tid)
            cur.close()
    except Exception as e:  # noqa: BLE001
        _log.debug("existing global_tags read failed (%s)", e)
    return out


def _read_legacy_tags(db_path: str) -> List[Dict[str, Any]]:
    out = []
    with connect_db(db_path) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute(
            "SELECT name, description, color FROM tags ORDER BY name"
        )
        for r in cur.fetchall():
            out.append(dict(r))
        cur.close()
    return out


def _read_legacy_tag_assignments(db_path: str) -> List[Dict[str, Any]]:
    out = []
    with connect_db(db_path) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute(
            "SELECT item_path, tag_name FROM tag_assignments "
            " ORDER BY tag_name, item_path"
        )
        for r in cur.fetchall():
            out.append(dict(r))
        cur.close()
    return out


def _read_derived_tag_index(db_path: str) -> Tuple[Set[str], Dict[str, List[Dict[str, Any]]]]:
    """Returns (set of distinct derived_tags, {derived_tag: [entries]})."""
    distinct: Set[str] = set()
    by_dt: Dict[str, List[Dict[str, Any]]] = {}
    with connect_db(db_path) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute(
            "SELECT id, uuid, derived_tag, folder_id, category, "
            "       season_number, episode_number "
            "  FROM library_entries "
            " WHERE derived_tag IS NOT NULL"
        )
        for r in cur.fetchall():
            d = dict(r)
            distinct.add(d["derived_tag"])
            by_dt.setdefault(d["derived_tag"], []).append(d)
        cur.close()
    return distinct, by_dt


def _read_folders_by_derived_tag(db_path: str) -> Dict[str, str]:
    """Returns {derived_tag: folder_id (UUID)}. If multiple folders
    share a derived_tag, picks the one with the most entries (the
    main one). Category-root folders for "Movies", "Commercials",
    etc. (Phase 1.7) are included."""
    out: Dict[str, str] = {}
    with connect_db(db_path) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute("""
            SELECT lf.derived_tag, lf.id,
                   (SELECT COUNT(*) FROM library_entries
                     WHERE folder_id = lf.id) AS n
              FROM library_folders lf
             ORDER BY lf.derived_tag, n DESC
        """)
        for r in cur.fetchall():
            dt = r["derived_tag"]
            if dt not in out:
                out[dt] = r["id"]
        cur.close()
    return out


def _read_station_confs(confs_dir: str) -> Dict[str, Dict[str, Any]]:
    """Returns {station_name: station_conf_dict}. station_name is the
    `network_name` field; falls back to filename stem."""
    out: Dict[str, Dict[str, Any]] = {}
    if not os.path.isdir(confs_dir):
        return out
    for fname in sorted(os.listdir(confs_dir)):
        if not fname.endswith(".json") or fname.endswith(".bak"):
            continue
        path = os.path.join(confs_dir, fname)
        try:
            with open(path) as f:
                d = json.load(f)
            sc = d.get("station_conf")
            if not isinstance(sc, dict):
                continue
            name = sc.get("network_name") or os.path.splitext(fname)[0]
            out[name] = sc
        except Exception as e:  # noqa: BLE001
            _log.warning("skipping %s (%s)", fname, e)
    return out


def _read_legacy_genres(confs_dir: str) -> Dict[str, Dict[str, Any]]:
    """Read confs/genres.json. Returns {genre_name: {color, shows: [...]}}.
    Empty dict if the file is missing — genres are optional. Schema
    matches what krevon/genres.py expects."""
    path = os.path.join(confs_dir, "genres.json")
    if not os.path.isfile(path):
        return {}
    try:
        with open(path) as f:
            d = json.load(f)
        if not isinstance(d, dict):
            return {}
        # Filter to only well-shaped entries (object value with
        # at least a `shows` list); ignores malformed rows.
        out = {}
        for k, v in d.items():
            if isinstance(v, dict) and isinstance(v.get("shows"), list):
                out[k] = v
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("genres.json unreadable (%s); treating as empty", e)
        return {}


def _read_overrides(db_path: str) -> List[Dict[str, Any]]:
    out = []
    with connect_db(db_path) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute(
            "SELECT id, station_name, source_ref, label, enabled, "
            "       source_type "
            "  FROM station_slot_overrides ORDER BY station_name, id"
        )
        for r in cur.fetchall():
            out.append(dict(r))
        cur.close()
    return out


def _read_entry_uuid_by_path(db_path: str) -> Dict[str, str]:
    """Map of library_entries.path → uuid. Programming Overlay's
    tag_assignments.item_path matches library_entries.path."""
    out: Dict[str, str] = {}
    with connect_db(db_path) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute("SELECT path, uuid FROM library_entries WHERE uuid IS NOT NULL")
        for r in cur.fetchall():
            out[r["path"]] = r["uuid"]
        cur.close()
    return out


def _read_entry_uuid_by_id(db_path: str) -> Dict[int, str]:
    out: Dict[int, str] = {}
    with connect_db(db_path) as conn:
        cur = conn.cursor()
        cur.execute("SELECT id, uuid FROM library_entries WHERE uuid IS NOT NULL")
        for r in cur.fetchall():
            out[r[0]] = r[1]
        cur.close()
    return out


# ----------------------------------------------------------------------
# Verification helper: simulate post-migration tag resolution
# ----------------------------------------------------------------------


def _simulate_tag_resolution(tag_id: str, *,
                              tags: List[ProjectedTag],
                              rules: List[ProjectedRule],
                              db_path: str,
                              entry_uuid_by_id: Dict[int, str],
                              ) -> Set[str]:
    """Walk the projected rules for `tag_id` and return the set of
    library_entries.uuid that the tag would expand to. Mirrors the
    runtime resolution algorithm in tags_io.resolve_tag_to_items but
    operates on the IN-MEMORY projection rather than committed DB
    rows. Used by the verification gate in dry-run mode.
    """
    rules_by_tag: Dict[str, List[ProjectedRule]] = {}
    for r in rules:
        rules_by_tag.setdefault(r.tag_id, []).append(r)
    items: Set[str] = set()
    visited: Set[str] = set()

    def walk(tid: str) -> None:
        if tid in visited:
            return
        visited.add(tid)
        for rule in rules_by_tag.get(tid, []):
            if rule.rule_type == "static_item":
                # ref_value is library_entries.uuid (post Phase 1.5)
                items.add(rule.ref_value)
            elif rule.rule_type == "folder_ref":
                # Resolve folder_id → entries by querying live DB.
                with connect_db(db_path) as conn:
                    cur = conn.cursor()
                    cur.execute(
                        "SELECT uuid FROM library_entries "
                        " WHERE folder_id = ? AND uuid IS NOT NULL",
                        (rule.ref_value,),
                    )
                    for row in cur.fetchall():
                        items.add(row[0])
                    cur.close()
            elif rule.rule_type == "show_ref":
                # Show resolution would query library_shows; not
                # produced by this migration projection but defensible
                # for completeness.
                pass
            elif rule.rule_type == "tag_ref":
                walk(rule.ref_value)

    walk(tag_id)
    return items


# ----------------------------------------------------------------------
# Phase 3b — commit the migration (writes!)
# ----------------------------------------------------------------------


@dataclass
class CommitResult:
    success: bool
    message: str
    report: Optional[MigrationReport] = None
    db_snapshot_path: Optional[str] = None
    confs_backup_dir: Optional[str] = None
    rows_written: Dict[str, int] = field(default_factory=dict)
    confs_rewritten: int = 0


def commit_global_tags_migration(*,
                                  db_path: Optional[str] = None,
                                  confs_dir: Optional[str] = None,
                                  force: bool = False,
                                  ) -> CommitResult:
    """Commit the projected migration to the live DB.

    TRIMMED Phase 3b SCOPE (2026-05-10): writes ONLY `global_tags`
    and `global_tag_membership_rules`. Does NOT rewrite day_block
    JSON, does NOT update `station_slot_overrides.source_ref`. The
    runtime continues to read legacy name-keyed strings until
    Phase 3.5 refactors those call sites.

    Workflow:
      1. Run dry-run; abort if commit_blockers non-empty (override
         with force=True only after careful inspection).
      2. Snapshot the SQLite DB to a sibling .pre_phase3b file.
      3. Open ONE transaction:
           - INSERT global_tags rows.
           - INSERT global_tag_membership_rules rows.
         Commit.

    DB snapshot kept on disk after success so admin can roll back
    during the retention window (legacy tables stay intact through
    Phase 3.5; Phase 3c removes them).

    `confs_dir` arg retained for compatibility with the dry-run
    signature, but no confs files are written.
    """
    if db_path is None:
        from krevon.station_manager import StationManager
        db_path = StationManager().server_conf["db_path"]
    if confs_dir is None:
        confs_dir = "confs"

    # Step 1 — dry-run + commit_safe gate (NOT abort_flag — that
    # includes informational-only blockers re: day_block/overrides).
    rep = dry_run_global_tags_migration(db_path=db_path, confs_dir=confs_dir)
    if not rep.commit_safe and not force:
        return CommitResult(
            success=False,
            message=(
                f"commit_safe=False "
                f"({len(rep.commit_blockers)} commit-blockers); "
                f"refusing to commit"
            ),
            report=rep,
        )

    ts = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    snapshot_path = f"{db_path}.pre_phase3b.{ts}"

    # Step 2 — DB snapshot via sqlite3 .backup (live + safe)
    try:
        with sqlite3.connect(db_path) as src:
            with sqlite3.connect(snapshot_path) as dst:
                src.backup(dst)
    except Exception as e:  # noqa: BLE001
        return CommitResult(
            success=False,
            message=f"DB snapshot failed: {e}",
            report=rep,
        )

    rows_written: Dict[str, int] = {
        "tags": 0,
        "rules": 0,
    }

    # Step 3 — single transaction for tag + rule writes.
    # ON CONFLICT DO NOTHING makes re-runs safe (idempotency guard
    # paired with dry_run's UUID re-use logic — together they let the
    # operator run --commit twice without error).
    try:
        with connect_db(db_path) as conn:
            cur = conn.cursor()
            for t in rep.tags_to_create:
                cur.execute(
                    "INSERT INTO global_tags "
                    "  (id, name, description, color, is_system, is_genre, "
                    "   station_name, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, "
                    "        CURRENT_TIMESTAMP, CURRENT_TIMESTAMP) "
                    "ON CONFLICT(id) DO NOTHING",
                    (t.proposed_id, t.name, t.description, t.color,
                     1 if t.is_system else 0,
                     1 if t.source == "genres_json" else 0,
                     t.station_name),
                )
                if cur.rowcount > 0:
                    rows_written["tags"] += 1
            for r in rep.rules_to_create:
                # Idempotency on (tag_id, rule_type, ref_value) — the
                # uq_tag_membership_dedup index from tags_io. Mint
                # fresh ids per row; ON CONFLICT skips the dup so the
                # existing rule stays untouched.
                cur.execute(
                    "INSERT INTO global_tag_membership_rules "
                    "  (id, tag_id, rule_type, ref_value, added_at) "
                    "VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP) "
                    "ON CONFLICT(tag_id, rule_type, ref_value) "
                    "DO NOTHING",
                    (r.proposed_id, r.tag_id, r.rule_type, r.ref_value),
                )
                if cur.rowcount > 0:
                    rows_written["rules"] += 1
            cur.close()
            conn.commit()
    except Exception as e:  # noqa: BLE001
        _restore_db_from_snapshot(db_path, snapshot_path)
        return CommitResult(
            success=False,
            message=f"DB transaction failed (rolled back from snapshot): {e}",
            report=rep,
            db_snapshot_path=snapshot_path,
        )

    return CommitResult(
        success=True,
        message=(
            f"committed (trimmed Phase 3b): "
            f"{rows_written['tags']} tags, "
            f"{rows_written['rules']} rules. "
            f"day_block + overrides untouched (Phase 3.5)."
        ),
        report=rep,
        db_snapshot_path=snapshot_path,
        confs_backup_dir=None,
        rows_written=rows_written,
        confs_rewritten=0,
    )


def commit_phase35_rewrites(*,
                              db_path: Optional[str] = None,
                              confs_dir: Optional[str] = None,
                              force: bool = False,
                              ) -> CommitResult:
    """Phase 3.5 (2026-05-10): rewrite day_block.tags string values to
    UUIDs in confs JSON, AND update station_slot_overrides.source_ref
    to UUIDs. Assumes Phase 3b's trimmed commit has already populated
    `global_tags` + `global_tag_membership_rules`.

    This is the surface that BROKE last time we tried it. The
    intervening work (tag_resolver, dual-keyed tag_metadata,
    UUID-tolerant GenreCatalog, sequence_api / osd / API call site
    refactors) means the runtime now handles whatever shape
    day_block.tags ends up holding. So the rewrite is safe to run.

    Workflow:
      1. Run dry-run; abort if any sequence-bound cell would
         resolve to a different content set under the projected
         rules (verification gate, locked Q9). `--force` bypasses
         after manual inspection.
      2. Snapshot the SQLite DB (PII-clean: just the tables we'll
         write).
      3. Backup every confs/*.json under runtime/phase35_backups/.
      4. Open ONE transaction:
           - UPDATE station_slot_overrides.source_ref → projected UUID
         Commit.
      5. Rewrite station confs JSON files with day_block UUIDs.
         If anything fails, restore both DB + confs.

    Returns the same CommitResult shape as Phase 3b's commit so the
    CLI / future REST surface can render it consistently.
    """
    if db_path is None:
        from krevon.station_manager import StationManager
        db_path = StationManager().server_conf["db_path"]
    if confs_dir is None:
        confs_dir = "confs"

    # Step 1 — dry-run + verification gate
    rep = dry_run_global_tags_migration(db_path=db_path, confs_dir=confs_dir)

    # Phase 3.5 needs the runtime to be UUID-tolerant — that means
    # the global_tags + rules data is already in place from Phase 3b's
    # commit. If counts are zero, that hasn't happened yet.
    if not rep.tags_to_create:
        return CommitResult(
            success=False,
            message=("dry-run produced 0 tags — Phase 3b's commit "
                     "needs to run before Phase 3.5's rewrite."),
            report=rep,
        )

    # Sequence-bound verification gate is the abort condition we care
    # about for 3.5. Other "abort_flag" sources (unresolved
    # day_block strings, unresolved override strings) are also
    # blocking here — those are EXACTLY the rows we're about to
    # rewrite, and we can't rewrite what we can't resolve.
    blocking = []
    if rep.sequence_cells_mismatched:
        blocking.append(
            f"{len(rep.sequence_cells_mismatched)} sequence-bound "
            f"cell(s) would resolve to different content")
    if rep.unresolved_day_block_strings:
        blocking.append(
            f"{len(rep.unresolved_day_block_strings)} day_block "
            f"cell(s) reference unknown tags")
    if rep.unresolved_override_strings:
        blocking.append(
            f"{len(rep.unresolved_override_strings)} override(s) "
            f"reference unknown tags")
    if blocking and not force:
        return CommitResult(
            success=False,
            message=(
                "Phase 3.5 rewrite refused — "
                + "; ".join(blocking)
                + ". Inspect dry-run output and resolve, then "
                  "re-run (or use --force after careful review)."
            ),
            report=rep,
        )

    ts = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    snapshot_path = f"{db_path}.pre_phase35.{ts}"
    runtime_backups = os.path.join(
        os.path.dirname(db_path) or ".",
        "phase35_backups",
    )
    os.makedirs(runtime_backups, exist_ok=True)
    confs_backup_dir = os.path.join(runtime_backups, f"confs.{ts}")

    # Step 2 — DB snapshot (used to undo the override UPDATE)
    try:
        with sqlite3.connect(db_path) as src:
            with sqlite3.connect(snapshot_path) as dst:
                src.backup(dst)
    except Exception as e:  # noqa: BLE001
        return CommitResult(
            success=False,
            message=f"DB snapshot failed: {e}",
            report=rep,
        )

    # Step 3 — confs backup
    try:
        os.makedirs(confs_backup_dir, exist_ok=True)
        import shutil
        for fname in os.listdir(confs_dir):
            if fname.endswith(".json"):
                shutil.copy2(
                    os.path.join(confs_dir, fname),
                    os.path.join(confs_backup_dir, fname),
                )
    except Exception as e:  # noqa: BLE001
        try:
            os.unlink(snapshot_path)
        except OSError:
            pass
        return CommitResult(
            success=False,
            message=f"confs backup failed: {e}",
            report=rep,
        )

    rows_written: Dict[str, int] = {"overrides_updated": 0}

    # Step 4 — override UPDATE in a single transaction
    try:
        with connect_db(db_path) as conn:
            cur = conn.cursor()
            for ov in rep.override_rewrites:
                cur.execute(
                    "UPDATE station_slot_overrides "
                    "   SET source_ref = ?, "
                    "       updated_at = CURRENT_TIMESTAMP "
                    " WHERE id = ?",
                    (ov["to"], ov["override_id"]),
                )
                rows_written["overrides_updated"] += cur.rowcount
            cur.close()
            conn.commit()
    except Exception as e:  # noqa: BLE001
        _restore_db_from_snapshot(db_path, snapshot_path)
        return CommitResult(
            success=False,
            message=f"override UPDATE failed (rolled back): {e}",
            report=rep,
            db_snapshot_path=snapshot_path,
            confs_backup_dir=confs_backup_dir,
        )

    # Step 5 — rewrite confs JSON files (day_block.tags strings → UUIDs)
    confs_rewritten = 0
    try:
        rewrites_by_station: Dict[str, List[Dict[str, Any]]] = {}
        for rw in rep.day_block_rewrites:
            rewrites_by_station.setdefault(rw["station"], []).append(rw)

        for fname in sorted(os.listdir(confs_dir)):
            if not fname.endswith(".json") or fname.endswith(".bak"):
                continue
            path = os.path.join(confs_dir, fname)
            try:
                with open(path) as f:
                    d = json.load(f)
                sc = d.get("station_conf")
                if not isinstance(sc, dict):
                    continue
                station_name = sc.get("network_name") or os.path.splitext(fname)[0]
                station_rewrites = rewrites_by_station.get(station_name, [])
                if not station_rewrites:
                    continue
                touched = False
                for rw in station_rewrites:
                    day = sc.get(rw["day"])
                    if not isinstance(day, dict):
                        continue
                    slot = day.get(rw["slot"])
                    if not isinstance(slot, dict):
                        continue
                    if slot.get("tags") == rw["from"]:
                        slot["tags"] = rw["to"]
                        touched = True
                if touched:
                    with open(path, "w", newline="\n") as f:
                        json.dump(d, f, indent=2)
                    confs_rewritten += 1
            except Exception as e:  # noqa: BLE001
                _restore_confs_from_backup(confs_dir, confs_backup_dir)
                _restore_db_from_snapshot(db_path, snapshot_path)
                return CommitResult(
                    success=False,
                    message=f"confs rewrite failed on {fname} ({e}); rolled back",
                    report=rep,
                    db_snapshot_path=snapshot_path,
                    confs_backup_dir=confs_backup_dir,
                )
    except Exception as e:  # noqa: BLE001
        _restore_confs_from_backup(confs_dir, confs_backup_dir)
        _restore_db_from_snapshot(db_path, snapshot_path)
        return CommitResult(
            success=False,
            message=f"confs rewrite phase failed ({e}); rolled back",
            report=rep,
            db_snapshot_path=snapshot_path,
            confs_backup_dir=confs_backup_dir,
        )

    return CommitResult(
        success=True,
        message=(
            f"Phase 3.5 rewrite committed: "
            f"{rows_written['overrides_updated']} overrides updated, "
            f"{confs_rewritten} station confs rewritten."
        ),
        report=rep,
        db_snapshot_path=snapshot_path,
        confs_backup_dir=confs_backup_dir,
        rows_written=rows_written,
        confs_rewritten=confs_rewritten,
    )


def _restore_db_from_snapshot(db_path: str, snapshot_path: str) -> None:
    """Roll back the live DB by copying the snapshot back over it.
    Caller has already aborted any open transaction. Best-effort."""
    try:
        import shutil
        shutil.copy2(snapshot_path, db_path)
    except Exception as e:  # noqa: BLE001
        _log.error("CRITICAL: failed to restore DB from snapshot %s: %s",
                   snapshot_path, e)


def _restore_confs_from_backup(confs_dir: str, backup_dir: str) -> None:
    """Roll back every conf file from the backup dir."""
    try:
        import shutil
        for fname in os.listdir(backup_dir):
            if fname.endswith(".json"):
                shutil.copy2(
                    os.path.join(backup_dir, fname),
                    os.path.join(confs_dir, fname),
                )
    except Exception as e:  # noqa: BLE001
        _log.error("CRITICAL: failed to restore confs from %s: %s",
                   backup_dir, e)


# ----------------------------------------------------------------------
# CLI entrypoint
# ----------------------------------------------------------------------


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(
        description="Phase 3a/3b: global tags migration (dry-run by default; --commit writes).",
    )
    ap.add_argument("--db", default=None,
                    help="Path to krevon SQLite DB. Defaults to live install.")
    ap.add_argument("--confs", default=None,
                    help="Path to station confs dir. Defaults to live install.")
    ap.add_argument("--summary-only", action="store_true",
                    help="Print summary counts + abort flag, omit large lists.")
    ap.add_argument("--json", action="store_true",
                    help="Emit full JSON report to stdout.")
    ap.add_argument("--commit", action="store_true",
                    help="PHASE 3b: actually write the migration. "
                         "Snapshots DB + confs first, runs in a transaction "
                         "with rollback on failure. Trimmed scope: writes "
                         "global_tags + global_tag_membership_rules only.")
    ap.add_argument("--commit-phase35", action="store_true",
                    help="PHASE 3.5: rewrite day_block.tags strings to "
                         "UUIDs in confs JSON + UPDATE "
                         "station_slot_overrides.source_ref to UUIDs. "
                         "Requires Phase 3b commit to have run first. "
                         "Re-arms the sequence-bound verification gate.")
    ap.add_argument("--force", action="store_true",
                    help="Bypass blocker checks. ONLY use after manually "
                         "inspecting the dry-run report.")
    args = ap.parse_args()

    if args.commit_phase35:
        result = commit_phase35_rewrites(
            db_path=args.db,
            confs_dir=args.confs,
            force=args.force,
        )
        print(f"=== Phase 3.5 commit — {datetime.utcnow().isoformat(timespec='seconds')} ===")
        print()
        print(f"success: {result.success}")
        print(f"message: {result.message}")
        if result.db_snapshot_path:
            print(f"db_snapshot: {result.db_snapshot_path}")
        if result.confs_backup_dir:
            print(f"confs_backup: {result.confs_backup_dir}")
        if result.rows_written:
            print(f"rows_written: {result.rows_written}")
        print(f"confs_rewritten: {result.confs_rewritten}")
        return 0 if result.success else 2

    if args.commit:
        result = commit_global_tags_migration(
            db_path=args.db,
            confs_dir=args.confs,
            force=args.force,
        )
        print(f"=== Phase 3b commit (trimmed) — {datetime.utcnow().isoformat(timespec='seconds')} ===")
        print()
        print(f"success: {result.success}")
        print(f"message: {result.message}")
        print()
        print("scope: writes global_tags + global_tag_membership_rules only.")
        print("       day_block JSON + override source_ref strings UNTOUCHED")
        print("       (deferred to Phase 3.5).")
        if result.db_snapshot_path:
            print(f"db_snapshot: {result.db_snapshot_path}")
        if result.rows_written:
            print(f"rows_written: {result.rows_written}")
        return 0 if result.success else 2

    rep = dry_run_global_tags_migration(db_path=args.db, confs_dir=args.confs)
    out = rep.to_dict()
    if args.json:
        print(json.dumps(out, indent=2))
        return 1 if rep.abort_flag else 0

    print(f"=== Phase 3a dry-run report — {rep.generated_at} ===")
    print()
    print(f"abort_flag:  {rep.abort_flag}  (informational; includes Phase 3.5 concerns)")
    print(f"commit_safe: {rep.commit_safe}  (gates trimmed Phase 3b commit)")
    if rep.blockers:
        print()
        print("BLOCKERS:")
        for b in rep.blockers:
            print(f"  - {b}")
    print()
    print("counts:")
    for k, v in rep.counts.items():
        print(f"  {k:<40}  {v}")
    if not args.summary_only:
        if rep.unresolved_day_block_strings:
            print()
            print(f"unresolved day_block strings ({len(rep.unresolved_day_block_strings)}):")
            for u in rep.unresolved_day_block_strings[:20]:
                print(f"  {u}")
            if len(rep.unresolved_day_block_strings) > 20:
                print(f"  ... and {len(rep.unresolved_day_block_strings) - 20} more")
        if rep.unresolved_override_strings:
            print()
            print(f"unresolved override strings ({len(rep.unresolved_override_strings)}):")
            for u in rep.unresolved_override_strings[:20]:
                print(f"  {u}")
        if rep.sequence_cells_mismatched:
            print()
            print(f"sequence cells MISMATCHED ({len(rep.sequence_cells_mismatched)}):")
            for m in rep.sequence_cells_mismatched[:10]:
                print(f"  {m}")
        if rep.sequence_cells_unverifiable:
            print()
            print(f"sequence cells unverifiable ({len(rep.sequence_cells_unverifiable)}):")
            for u in rep.sequence_cells_unverifiable[:10]:
                print(f"  {u}")
    return 1 if rep.abort_flag else 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
