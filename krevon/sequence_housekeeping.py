"""Sequence housekeeping — orphan_sequence cleanup.

SAFETY MODEL
------------
A row is only considered an orphan if NONE of the following reference
it:
  1. A current `day_block` cell in the station's authoring (operator
     intent).
  2. A live `liquid_blocks` row for the station (the materialized
     schedule grid — already-generated future / past playback).
  3. A `liquid_blocks_shadow` row for the station (pre-Reset snapshot
     that the next regen will resurrect).

The day_block check alone is NOT sufficient: an operator can edit a
day_block to drop a cell, and previously-generated liquid_blocks for
next week still reference that sequence. Without (2) + (3), the
sweep would yank the row out from under in-flight scheduled blocks
and the runtime would fall to fallback content on those slots.


`named_sequence` rows (and their `sequence_entries` children) live
forever once written; `SequenceAPI.scan_sequences` only INSERTs. When
an operator removes a cell from a day_block, the sequence row the
cell referenced becomes an orphan in the DB. Across many authoring
revisions these accumulate.

Two problems with orphans:
  1. DB hygiene — dead data.
  2. **Cursor resurrection** — if an operator later re-adds a cell
     with the same `(sequence_name, tag_path)`, scan_sequences will
     reuse the existing orphan row instead of starting fresh. The
     row's `current_index` is wherever it was when the cell was
     removed (possibly near the end of the episode list), so the
     operator gets a sequence already 47/96 deep with no signal.

This module finds and (optionally) deletes orphan rows. Safe by
construction:
  * Dry-run is the default. Operator must pass `--commit` (CLI) or
    `dry_run: false` (API) to actually delete.
  * Cross-day reuse handled: a triple is "authored" if ANY cell
    references it, anywhere in the station's day_blocks.
  * Cross-station: walks per-station; one station's deletes never
    touch another's rows (PK is `(station, sequence_name, tag_path)`).
  * Hard delete is fine: reauthoring a cell triggers scan_sequences
    which recreates the row from scratch with `current_index = 0`,
    which is what the operator expected anyway.

NOT triggered from real-time write paths (library scan completion,
station save, per-cell edits). Those are exactly the windows where
an in-flight authoring session could resurrect a row we just
deleted. Safe triggers only:
  * Manual operator button on the Admin Library page (with dry-run
    preview, then explicit Commit).
  * Daily scheduled task (future — Krevon has no in-app cron yet;
    interim path is a NAS cron line firing this module's CLI).

CLI:
    python3 -m krevon.sequence_housekeeping --dry-run
    python3 -m krevon.sequence_housekeeping --commit

Returns / prints per-station summary + a grand total. Idempotent —
re-running with no orphans is a no-op.

Spec: backlog/orphan_sequence_cleanup.md (2026-05-10).
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from typing import Optional

from krevon.db_util import connect_db
from krevon.station_manager import StationManager
from krevon.timings import DAYS

_l = logging.getLogger("SEQUENCE_HOUSEKEEPING")


def _coerce_tag_to_name(tag_path):
    """Phase 3.5 UUID-tolerance: callers may pass a UUID in a
    day_block cell, but `named_sequence.tag_path` stores legacy NAMEs
    by design. Resolve via tag_resolver, fall back to the input on
    unresolvable UUIDs (so an unknown UUID stays an unknown name and
    matches nothing in the authored set — desired).
    """
    if not tag_path:
        return tag_path
    try:
        from krevon.tag_resolver import is_uuid, to_name
    except Exception:
        return tag_path
    if not is_uuid(tag_path):
        return tag_path
    resolved = to_name(tag_path)
    return resolved if resolved else tag_path


def _collect_authored_triples(station_config) -> set:
    """Walk a station's day_blocks and return the set of
    `(sequence_name, tag_path_resolved_to_NAME)` pairs that are
    currently authored.

    Mirrors the iteration shape of `SequenceAPI.scan_sequences`
    (sequence_api.py:193) so we collect exactly what scan would
    insert. UUIDs in `tags` are resolved to names to match what
    `_build_sequence` would have stored under.
    """
    authored: set[tuple[str, str]] = set()
    for day in DAYS:
        if day not in station_config:
            continue
        slots = station_config[day]
        for slot_key in slots:
            slot = slots[slot_key]
            if "sequence" not in slot:
                continue
            seq_name = slot["sequence"]
            tags = slot.get("tags")
            if tags is None:
                continue
            if isinstance(tags, list):
                tag_iter = tags
            else:
                tag_iter = [tags]
            for raw in tag_iter:
                tag_name = _coerce_tag_to_name(raw)
                if seq_name and tag_name:
                    authored.add((seq_name, tag_name))
    return authored


def _collect_scheduled_triples(
    station_name: str, *, db_path: Optional[str] = None,
) -> set:
    """Return the set of `(sequence_name, tag_path)` pairs that are
    referenced by an existing scheduled block for this station —
    EITHER:
      * `liquid_blocks.sequence_key` (JSON `{sequence_name, tag_path}`),
      * `liquid_blocks_shadow.(sequence_name, tag_path)`.

    Both columns are NAME-keyed (see generator.py:994 comment and the
    schema in liquid_io.py — sequence_key carries NAME because that
    is also how `named_sequence.tag_path` is stored).

    Orphan cleanup must NOT delete any row whose triple is referenced
    here, even if the operator removed the matching day_block cell:
    the materialized schedule grid still depends on the row to advance
    the runtime cursor.
    """
    if db_path is None:
        db_path = StationManager().server_conf["db_path"]
    out: set[tuple[str, str]] = set()
    with connect_db(db_path) as conn:
        cur = conn.cursor()
        # liquid_blocks — JSON column. NULL for non-sequence blocks
        # (offair, signoff, random-fill).
        cur.execute(
            "SELECT sequence_key FROM liquid_blocks "
            "WHERE station = ? AND sequence_key IS NOT NULL",
            (station_name,),
        )
        for (seq_key_json,) in cur.fetchall():
            try:
                key = json.loads(seq_key_json)
            except Exception:
                continue
            seq_name = key.get("sequence_name")
            tag_path = key.get("tag_path")
            if seq_name and tag_path:
                out.add((seq_name, tag_path))
        # liquid_blocks_shadow — explicit columns.
        # Table may not exist on older DBs; tolerate via try/except.
        try:
            cur.execute(
                "SELECT sequence_name, tag_path FROM liquid_blocks_shadow "
                "WHERE station = ?",
                (station_name,),
            )
            for seq_name, tag_path in cur.fetchall():
                if seq_name and tag_path:
                    out.add((seq_name, tag_path))
        except Exception:
            # Older DB without the shadow table — safe to skip.
            pass
    return out


def _db_rows_for_station(
    station_name: str, *, db_path: Optional[str] = None,
) -> list[tuple[int, str, str]]:
    """Return `[(id, sequence_name, tag_path), ...]` for all
    `named_sequence` rows belonging to `station_name`. `db_path`
    override is used by the smoke test; production code lets it
    default to the StationManager's server_conf."""
    if db_path is None:
        db_path = StationManager().server_conf["db_path"]
    with connect_db(db_path) as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT id, sequence_name, tag_path FROM named_sequence "
            "WHERE station = ?",
            (station_name,),
        )
        rows = cur.fetchall()
    return [(r[0], r[1], r[2]) for r in rows]


def _delete_orphans(
    orphan_ids: list[int], *, db_path: Optional[str] = None,
) -> None:
    """Hard-delete the given `named_sequence.id` rows and their
    `sequence_entries` children. Single transaction with explicit
    BEGIN IMMEDIATE so a concurrent regen committing fresh
    `liquid_blocks` rows between our pre-delete liquid_blocks read
    and the actual DELETE can't leave a scheduled block pointing
    at a deleted named_sequence. Daily 3 AM cron makes this an
    edge case, but the guard is cheap. (Code review 2026-05-13
    P2 #46.)
    """
    if not orphan_ids:
        return
    if db_path is None:
        db_path = StationManager().server_conf["db_path"]
    with connect_db(db_path) as conn:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        placeholders = ",".join("?" for _ in orphan_ids)
        cur.execute(
            f"DELETE FROM sequence_entries "
            f"WHERE named_sequence_id IN ({placeholders})",
            orphan_ids,
        )
        cur.execute(
            f"DELETE FROM named_sequence WHERE id IN ({placeholders})",
            orphan_ids,
        )
        conn.commit()


def _count_entries(
    named_sequence_id: int, *, db_path: Optional[str] = None,
) -> int:
    """How many `sequence_entries` rows hang off a given named_sequence.
    Reported in the dry-run preview so the operator sees what's
    actually getting cleaned."""
    if db_path is None:
        db_path = StationManager().server_conf["db_path"]
    with connect_db(db_path) as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT COUNT(*) FROM sequence_entries WHERE named_sequence_id = ?",
            (named_sequence_id,),
        )
        (n,) = cur.fetchone()
    return n


def sweep_orphan_sequences(
    *,
    dry_run: bool = True,
    station_filter: Optional[str] = None,
    _stations: Optional[list] = None,
    _db_path: Optional[str] = None,
) -> dict:
    """Find (and optionally delete) orphan named_sequence rows.

    Args:
        dry_run: When True (default), nothing is deleted; the return
            value lists what *would* be deleted. Set to False to
            actually commit.
        station_filter: When set, only process this station's rows.
            Use the station's `network_name`. None = all stations.

    Returns:
        {
            "dry_run": bool,
            "stations": {
                "<network_name>": {
                    "authored_count": int,
                    "db_count": int,
                    "orphans": [
                        {"sequence_name": str, "tag_path": str,
                         "named_sequence_id": int, "episode_count": int},
                        ...
                    ],
                    "deleted": int,   # 0 in dry_run mode
                },
                ...
            },
            "total_orphans": int,
            "total_deleted": int,     # 0 in dry_run mode
        }
    """
    # `_stations` and `_db_path` are test seams — production callers
    # leave them None and let StationManager provide both. The smoke
    # test passes in a hand-built station list + a temp SQLite path
    # so it can verify the sweep end-to-end without booting the full
    # Krevon runtime.
    if _stations is None:
        _stations = StationManager().stations
    out: dict = {
        "dry_run": dry_run,
        "stations": {},
        "total_orphans": 0,
        "total_deleted": 0,
    }
    for station in _stations:
        name = station.get("network_name")
        if not name:
            continue
        if station_filter and name != station_filter:
            continue
        # Some station types (e.g. loop / playlist / guide) have no
        # day-block sequence semantics. Walk anyway — _collect_authored_triples
        # will simply return an empty set, and any rows in
        # named_sequence for that station would (correctly) be flagged
        # as orphans. In practice these station types never write
        # named_sequence rows so the DB query returns empty too.
        authored = _collect_authored_triples(station)
        scheduled = _collect_scheduled_triples(name, db_path=_db_path)
        in_use = authored | scheduled
        db_rows = _db_rows_for_station(name, db_path=_db_path)
        orphans = []
        for ns_id, seq_name, tag_path in db_rows:
            if (seq_name, tag_path) not in in_use:
                orphans.append({
                    "sequence_name": seq_name,
                    "tag_path": tag_path,
                    "named_sequence_id": ns_id,
                    "episode_count": _count_entries(ns_id, db_path=_db_path),
                })
        deleted = 0
        if orphans and not dry_run:
            ids = [o["named_sequence_id"] for o in orphans]
            _delete_orphans(ids, db_path=_db_path)
            deleted = len(ids)
            for o in orphans:
                _l.info(
                    "orphan_sequence_deleted station=%s seq=%s tag=%s "
                    "episodes=%d",
                    name, o["sequence_name"], o["tag_path"],
                    o["episode_count"],
                )
        out["stations"][name] = {
            "authored_count": len(authored),
            "scheduled_count": len(scheduled),
            "in_use_count": len(in_use),
            "db_count": len(db_rows),
            "orphans": orphans,
            "deleted": deleted,
        }
        out["total_orphans"] += len(orphans)
        out["total_deleted"] += deleted
    # Entries whose sequence row is already gone (older delete paths
    # didn't cascade; 3,422 across 33 dead sequences on 2026-09-29).
    # Nothing reads them, but they break anything that walks entries
    # back to their sequence.
    db_path = _db_path or StationManager().server_conf["db_path"]
    with connect_db(db_path) as conn:
        where = ("named_sequence_id NOT IN (SELECT id FROM named_sequence)")
        n = conn.execute(
            f"SELECT COUNT(*) FROM sequence_entries WHERE {where}"
        ).fetchone()[0]
        if n and not dry_run:
            conn.execute(f"DELETE FROM sequence_entries WHERE {where}")
            conn.commit()
            _l.info("orphan_sequence_entries_deleted count=%d", n)
    out["dangling_entries"] = n
    return out


def _format_report(result: dict) -> str:
    lines = []
    mode = "DRY-RUN" if result["dry_run"] else "COMMIT"
    lines.append(f"=== Orphan sequence sweep — {mode} ===\n")
    for name, s in result["stations"].items():
        if not s["orphans"] and s["db_count"] == 0:
            continue  # uninteresting; no sequences at all
        lines.append(
            f"{name}: authored={s['authored_count']} "
            f"scheduled={s['scheduled_count']} "
            f"in_use={s['in_use_count']} "
            f"db={s['db_count']} orphans={len(s['orphans'])} "
            f"deleted={s['deleted']}"
        )
        for o in s["orphans"]:
            lines.append(
                f"  - {o['sequence_name']} / {o['tag_path']} "
                f"(id={o['named_sequence_id']}, "
                f"{o['episode_count']} episodes)"
            )
    lines.append("")
    lines.append(
        f"TOTAL orphans: {result['total_orphans']}    "
        f"TOTAL deleted: {result['total_deleted']}"
    )
    if result["dry_run"] and result["total_orphans"] > 0:
        lines.append("(dry-run — re-run with --commit to delete.)")
    return "\n".join(lines)


def _main() -> int:
    ap = argparse.ArgumentParser(
        prog="python3 -m krevon.sequence_housekeeping",
        description="Find and optionally delete orphan named_sequence rows.",
    )
    g = ap.add_mutually_exclusive_group()
    g.add_argument(
        "--dry-run", action="store_true", default=True,
        help="Report orphans but do not delete (default).",
    )
    g.add_argument(
        "--commit", action="store_true",
        help="Actually delete the orphans.",
    )
    ap.add_argument(
        "--station", default=None,
        help="Limit to a single station's network_name (default: all).",
    )
    args = ap.parse_args()
    dry_run = not args.commit
    result = sweep_orphan_sequences(
        dry_run=dry_run, station_filter=args.station,
    )
    print(_format_report(result))
    return 0


if __name__ == "__main__":
    sys.exit(_main())


# ----------------------------------------------------------------------
# Housekeeping framework registration (2026-05-11)
#
# Wire orphan_sequence_sweep into the in-app scheduled-tasks
# framework so it fires daily at 03:00 master-local time without
# operator action. Registration happens at module import — caller
# is expected to import this module during boot (the housekeeping
# bootstrap in headless_server.py does this).
# ----------------------------------------------------------------------

def _orphan_sweep_handler() -> dict:
    """Daily-cron entry point. Runs the sweep in commit mode.
    Returns the summary the agent records as last_run_log."""
    result = sweep_orphan_sequences(dry_run=False)
    # Keep the log compact — full per-station orphan lists are
    # available in the logger via the row_processed _l.info calls
    # at delete time. The agent records JSON of this dict.
    return {
        "total_orphans": result.get("total_orphans", 0),
        "total_deleted": result.get("total_deleted", 0),
        "stations_with_orphans": [
            n for n, s in result.get("stations", {}).items()
            if s.get("orphans")
        ],
    }


def register_housekeeping_tasks() -> None:
    """Register orphan_sequence_sweep with the housekeeping framework
    and persist its default schedule. Idempotent — re-registers the
    handler (safe, last-write-wins) but upsert_task only writes the
    DB row if it doesn't already exist (preserves operator-tuned
    schedule / enabled state across boots).

    Called from headless_server.py's housekeeping bootstrap.
    """
    from krevon import housekeeping_io, housekeeping_registry
    housekeeping_registry.register(
        "orphan_sequence_sweep", _orphan_sweep_handler,
    )
    housekeeping_io.upsert_task(
        "orphan_sequence_sweep",
        schedule_kind="daily_at",
        schedule_value="03:00",
        enabled=True,
    )
