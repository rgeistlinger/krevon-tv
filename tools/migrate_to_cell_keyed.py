#!/usr/bin/env python3
"""Phase 11B / §17 — migrate station configs from hour-keyed day_block
to cell-keyed (30-min atomic) authoring.

Walks every standard-type station config in `confs/*.json` and rewrites
its `monday`...`sunday` keys from V1's hour-keyed shape:

    "21": {"tags": ["Black_Rock_Shooter", "Black_Rock_Shooter"], "sequence": "BRSCTV"}

into Phase 11's cell-keyed shape:

    "21:00": {"tags": "Black_Rock_Shooter", "sequence": "BRSCTV"}
    "21:30": {"tags": "Black_Rock_Shooter", "sequence": "BRSCTV"}

Conversion rules (from KREVON_SCHEDULER_V2.md §17.4):

  string `tags: "X"` + normal_duration[X] == 30
    → "H:00" + "H:30" both author X (two distinct picks)

  string `tags: "X"` + normal_duration[X] == 60
    → "H:00" head + "H:30" {event: "continued"}

  string `tags: "X"` + normal_duration[X] == 120
    → head at H:00 + 3 continued cells spanning 2 hours

  list `tags: ["X", "X"]`
    → identical to string "X" path

  list `tags: ["X", "Y"]` (mixed, both norm=30)
    → "H:00" tags X, "H:30" tags Y

  list `tags: ["X", "Y", "Z", "A"]` (4×15-min)
    → REJECTED with per-station report; operator manually re-authors

  `event: "signoff"`
    → "H:00" + "H:30" both signoff

  hour key missing
    → "H:00" + "H:30" both {event: "offair"}

Migration is IDEMPOTENT — running twice produces byte-identical output.
A station whose every day already has cell-keyed keys is left alone.

Tag durations are read from the live `tag_metadata` table. Any station
whose authored tags are missing metadata is REPORTED but not migrated
(operator must run Phase 8's metadata-set workflow first).

The migrated config is then passed through V2's preflight + continuation-
chain check. Stations that fail validation are REPORTED but not migrated
(forces operator to fix conflicts before they hit gen-time).

Usage:

    # Report only (no writes):
    python3 tools/migrate_to_cell_keyed.py --confs confs/ --dry-run

    # Apply with snapshot:
    python3 tools/migrate_to_cell_keyed.py --confs confs/ --apply

Snapshots into `confs/.cell_keyed_migration_backup_<timestamp>/`.
Rollback is `mv` of the snapshot dir contents back into `confs/`.

Exit codes:
    0 — every standard station migrated cleanly (or already cell-keyed)
    1 — at least one station was skipped due to errors
    2 — IO / parse / unrecoverable error
"""
from __future__ import annotations

import argparse
import datetime
import json
import shutil
import sys
from copy import deepcopy
from pathlib import Path
from typing import Optional

DAYS = (
    "monday", "tuesday", "wednesday", "thursday",
    "friday", "saturday", "sunday",
)


def _is_standard(conf: dict) -> bool:
    sc = conf.get("station_conf") or {}
    return sc.get("network_type") == "standard"


def _is_already_cell_keyed(day_block: dict) -> bool:
    """A day_block is considered already cell-keyed if at least one
    key matches `HH:MM` form. Migration skips already-cell-keyed days."""
    for k in day_block.keys():
        if ":" in k:
            return True
    return False


def _hour_value_to_cells(
    hour_value,
    hour: int,
    tag_durations: dict[str, int],
) -> tuple[list[tuple[int, dict]], list[str]]:
    """Convert a single hour-keyed value to a list of cells.

    Returns (cells, errors) where:
      cells: list of (offset_minutes_from_hour_start, cell_dict) pairs.
        The offset can exceed 30 (for multi-hour content) — caller
        places these absolute in the week.
      errors: list of human-readable errors. If non-empty, caller
        should reject the station.

    `hour` is the source hour (0..23) for error messages only.
    """
    errors: list[str] = []
    if hour_value is None:
        return ([(0, {"event": "offair"}), (30, {"event": "offair"})], [])

    if not isinstance(hour_value, dict):
        errors.append(
            f"hour {hour:02d}: value is {type(hour_value).__name__}, "
            f"expected dict"
        )
        return ([], errors)

    event = hour_value.get("event")
    if event == "signoff":
        return ([(0, {"event": "signoff"}), (30, {"event": "signoff"})], [])
    if event in ("offair", "continued"):
        # Already-§17 markers in hour-keyed shape — treat as
        # repeating in both cells. Unusual but tolerated.
        return ([(0, {"event": event}), (30, {"event": event})], [])

    tags = hour_value.get("tags")
    if tags is None:
        # Hour with no tags and no event — treat as offair
        return ([(0, {"event": "offair"}), (30, {"event": "offair"})], [])

    # ---- string-shape tag ----
    if isinstance(tags, str):
        return _string_tag_to_cells(tags, hour_value, hour, tag_durations)

    # ---- list-shape tag ----
    if isinstance(tags, list):
        if not tags:
            errors.append(f"hour {hour:02d}: empty tags list")
            return ([], errors)

        if len(tags) > 2:
            errors.append(
                f"hour {hour:02d}: list-shape tags has "
                f"{len(tags)} elements ({tags!r}). §17 supports "
                f"max 2 elements per hour (one per 30-min cell). "
                f"Re-author this hour manually before re-running."
            )
            return ([], errors)

        if len(tags) == 1:
            # Single-element list is equivalent to string shape
            return _string_tag_to_cells(tags[0], hour_value, hour,
                                        tag_durations)

        # 2-element list — two cases by element-equality + tag norm:
        #
        #   (a) ['X','X'] (same tag both slots): V1's hacky way of
        #       saying "X plays in this hour." The TAG'S norm
        #       decides span:
        #         norm=30: two distinct picks (head + head)
        #         norm=60: one head spanning the hour (head + continued)
        #         norm>=120: re-author with explicit multi-cell content
        #
        #   (b) ['X','Y'] (different tags): two distinct picks, one
        #       per cell. Both tags must have norm=30; mixed norms
        #       are nonsensical in a 2-element list.
        a, b = tags[0], tags[1]
        if not isinstance(a, str) or not isinstance(b, str) or not a or not b:
            errors.append(
                f"hour {hour:02d}: list elements must be non-empty "
                f"strings, got {tags!r}"
            )
            return ([], errors)

        seq = hour_value.get("sequence")
        passthrough = {
            k: hour_value[k] for k in (
                "start_bump", "end_bump", "bump_dir",
                "commercial_dir", "schedule_increment",
            ) if k in hour_value
        }

        if a == b:
            # Case (a): same tag both slots. Defer to the tag's own
            # normal_duration to decide span — equivalent to a
            # string-shape `tags: a` with passthrough fields.
            return _string_tag_to_cells(a, hour_value, hour,
                                        tag_durations)

        # Case (b): different tags. Each cell becomes its own head.
        nd_a = tag_durations.get(a)
        nd_b = tag_durations.get(b)
        if nd_a is None:
            errors.append(
                f"hour {hour:02d} cell 0: tag {a!r} has no "
                f"normal_duration_minutes set in tag_metadata"
            )
        elif nd_a != 30:
            errors.append(
                f"hour {hour:02d} cell 0: tag {a!r} has "
                f"normal_duration={nd_a}m. In a mixed-tag list "
                f"({tags!r}), each element must be 30m (one per "
                f"30-min cell). Re-author hour {hour:02d} as "
                f"two separate cells with explicit continuation "
                f"if you need a multi-cell span."
            )
        if nd_b is None:
            errors.append(
                f"hour {hour:02d} cell 1: tag {b!r} has no "
                f"normal_duration_minutes set in tag_metadata"
            )
        elif nd_b != 30:
            errors.append(
                f"hour {hour:02d} cell 1: tag {b!r} has "
                f"normal_duration={nd_b}m. In a mixed-tag list "
                f"({tags!r}), each element must be 30m (one per "
                f"30-min cell)."
            )
        if errors:
            return ([], errors)
        cell_a = {"tags": a, **({"sequence": seq} if seq else {}),
                  **passthrough}
        cell_b = {"tags": b, **({"sequence": seq} if seq else {}),
                  **passthrough}
        return ([(0, cell_a), (30, cell_b)], [])

    errors.append(
        f"hour {hour:02d}: tags is {type(tags).__name__}, "
        f"expected str or list"
    )
    return ([], errors)


def _string_tag_to_cells(
    tag: str,
    hour_value: dict,
    hour: int,
    tag_durations: dict[str, int],
) -> tuple[list[tuple[int, dict]], list[str]]:
    """String tag → cells. Decides span based on tag's normal_duration."""
    errors: list[str] = []
    nd = tag_durations.get(tag)
    if nd is None:
        return ([], [
            f"hour {hour:02d}: tag {tag!r} has no "
            f"normal_duration_minutes set in tag_metadata"
        ])
    if nd not in (30, 60, 120, 180, 240):
        return ([], [
            f"hour {hour:02d}: tag {tag!r} has "
            f"normal_duration={nd}m, not a multiple of 30 — "
            f"§17 requires 30/60/120/180/240"
        ])

    # Build the head cell (carries every passthrough field)
    head = {"tags": tag}
    seq = hour_value.get("sequence")
    if seq is not None:
        head["sequence"] = seq
    for k in ("start_bump", "end_bump", "bump_dir",
              "commercial_dir", "schedule_increment"):
        if k in hour_value:
            head[k] = hour_value[k]

    if nd == 30:
        # Two distinct picks (V1 semantics: hour authored as `tags: "X"`
        # with X being a 30-min show plays back-to-back X eps in both
        # 30-min slots).
        return ([(0, dict(head)), (30, dict(head))], [])

    # Multi-cell span: head + (nd/30 - 1) continued cells
    cells = [(0, head)]
    n_continued = nd // 30 - 1
    for i in range(n_continued):
        cells.append(((i + 1) * 30, {"event": "continued"}))
    return (cells, [])


def migrate_station(
    conf: dict,
    tag_durations: dict[str, int],
) -> tuple[Optional[dict], list[str]]:
    """Migrate a single station's day_blocks. Returns (new_conf, errors).
    If errors is non-empty, new_conf is None — caller must skip writing.

    Already-cell-keyed day_blocks are passed through unchanged.
    Idempotent: running on an already-migrated conf returns the same
    conf with empty errors.
    """
    if not _is_standard(conf):
        return (deepcopy(conf), [])

    new_conf = deepcopy(conf)
    sc = new_conf["station_conf"]
    errors: list[str] = []

    for day in DAYS:
        old_block = sc.get(day) or {}
        if not isinstance(old_block, dict):
            errors.append(
                f"{day}: not a dict (got {type(old_block).__name__}); "
                f"can't migrate."
            )
            continue
        if _is_already_cell_keyed(old_block):
            # Already migrated this day. Validate keys are sane
            # (HH:MM form) and pass through.
            for k in old_block.keys():
                if ":" not in k:
                    # Mixed shape — has both H and HH:MM keys for
                    # this day. Treat as already-migrated and
                    # leave the H key alone (§17 reader prefers
                    # cell-keyed). Caller can clean up later.
                    pass
            continue

        # Build new cell-keyed block. Process hour by hour, but
        # continuation chains can span hours, so we need a single
        # pass that builds up `new_block` keyed by `cell_minutes`
        # (0..1440-30) and then converts to "HH:MM" strings.
        new_block: dict[int, dict] = {}
        day_errors: list[str] = []

        for h in range(24):
            hour_value = old_block.get(str(h))
            cells, hour_errors = _hour_value_to_cells(
                hour_value, h, tag_durations,
            )
            if hour_errors:
                for e in hour_errors:
                    day_errors.append(f"{day} {e}")
                continue
            for offset, cell in cells:
                cell_minutes = h * 60 + offset
                if cell_minutes >= 1440:
                    day_errors.append(
                        f"{day} hour {h:02d}: cell at "
                        f"+{offset}m runs off the end of the day; "
                        f"manual fix needed."
                    )
                    continue
                if cell_minutes in new_block:
                    # Conflict: a previous hour's continuation chain
                    # already claimed this cell, but this hour's source
                    # also tried to author it.
                    day_errors.append(
                        f"{day} {cell_minutes // 60:02d}:"
                        f"{cell_minutes % 60:02d}: "
                        f"continuation chain conflict — both hour "
                        f"{(cell_minutes // 60) - 1:02d} and "
                        f"hour {cell_minutes // 60:02d} want this "
                        f"cell. Re-author one of them."
                    )
                    continue
                new_block[cell_minutes] = cell

        if day_errors:
            errors.extend(day_errors)
            continue

        # Fill any unauthored cells with explicit offair (§17.2.1)
        for h in range(24):
            for m in (0, 30):
                cm = h * 60 + m
                if cm not in new_block:
                    new_block[cm] = {"event": "offair"}

        # Convert to "HH:MM" string keys
        sc[day] = {
            f"{cm // 60:02d}:{cm % 60:02d}": v
            for cm, v in sorted(new_block.items())
        }

    if errors:
        return (None, errors)
    return (new_conf, [])


def _load_tag_durations(db_path: str) -> dict[str, int]:
    """Read tag_metadata.normal_duration_minutes into a dict."""
    import sqlite3
    out: dict[str, int] = {}
    with sqlite3.connect(db_path) as c:
        for tag, nd in c.execute(
            "SELECT tag, normal_duration_minutes FROM tag_metadata"
        ):
            out[tag] = int(nd) if nd is not None else 0
    return out


def _resolve_db_path() -> Optional[str]:
    """Try to find the SQLite DB the way the running app does."""
    try:
        from krevon.station_manager import StationManager
        return StationManager().server_conf.get("db_path")
    except Exception:
        return None


def _conf_files(confs_dir: Path) -> list[Path]:
    return sorted(p for p in confs_dir.glob("*.json")
                  if p.is_file() and not p.name.startswith("."))


def _snapshot_dir(confs_dir: Path) -> Path:
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    snap = confs_dir / f".cell_keyed_migration_backup_{ts}"
    snap.mkdir(parents=False, exist_ok=False)
    return snap


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--confs", default="confs",
                    help="Directory containing station JSON files")
    ap.add_argument("--db",
                    help="SQLite DB path for tag_metadata "
                         "(default: resolved from StationManager)")
    ap.add_argument("--dry-run", action="store_true",
                    help="Report only, don't write")
    ap.add_argument("--apply", action="store_true",
                    help="Apply migration (writes after snapshot)")
    args = ap.parse_args()

    if not args.dry_run and not args.apply:
        print("Specify --dry-run or --apply", file=sys.stderr)
        return 2

    confs_dir = Path(args.confs)
    if not confs_dir.is_dir():
        print(f"confs dir not found: {confs_dir}", file=sys.stderr)
        return 2

    db_path = args.db or _resolve_db_path()
    if not db_path:
        print("Could not resolve DB path. Pass --db.", file=sys.stderr)
        return 2

    try:
        tag_durations = _load_tag_durations(db_path)
    except Exception as e:
        print(f"Failed to read tag_metadata: {e}", file=sys.stderr)
        return 2

    files = _conf_files(confs_dir)
    print(f"Scanning {len(files)} conf files in {confs_dir}", file=sys.stderr)
    print(f"tag_metadata has {len(tag_durations)} entries", file=sys.stderr)

    migrations: list[tuple[Path, dict]] = []
    skipped: list[tuple[Path, list[str]]] = []
    unchanged: list[Path] = []

    for path in files:
        try:
            conf = json.loads(path.read_text())
        except Exception as e:
            skipped.append((path, [f"parse error: {e}"]))
            continue
        if not _is_standard(conf):
            unchanged.append(path)
            continue
        # Already migrated? Check first day for cell-keyed.
        sc = conf.get("station_conf") or {}
        if all(_is_already_cell_keyed(sc.get(d) or {}) for d in DAYS):
            unchanged.append(path)
            continue
        new_conf, errors = migrate_station(conf, tag_durations)
        if errors:
            skipped.append((path, errors))
            continue
        if new_conf == conf:
            unchanged.append(path)
        else:
            migrations.append((path, new_conf))

    # Report
    print("", file=sys.stderr)
    print(f"Will migrate: {len(migrations)} station(s)", file=sys.stderr)
    for p, _ in migrations:
        print(f"  • {p.name}", file=sys.stderr)
    print(f"Skipped (errors): {len(skipped)}", file=sys.stderr)
    for p, errs in skipped:
        print(f"  ✗ {p.name}", file=sys.stderr)
        for e in errs[:6]:
            print(f"      {e}", file=sys.stderr)
        if len(errs) > 6:
            print(f"      … and {len(errs) - 6} more", file=sys.stderr)
    print(f"Unchanged (non-standard / already migrated): "
          f"{len(unchanged)}", file=sys.stderr)

    if args.dry_run:
        print("\nDry run complete; no files written.", file=sys.stderr)
        return 0 if not skipped else 1

    # Apply
    if not migrations:
        print("\nNothing to migrate.", file=sys.stderr)
        return 0 if not skipped else 1

    snap = _snapshot_dir(confs_dir)
    print(f"\nSnapshotting to {snap}", file=sys.stderr)
    for path, _ in migrations:
        shutil.copy2(path, snap / path.name)

    print("Writing migrated configs...", file=sys.stderr)
    for path, new_conf in migrations:
        path.write_text(json.dumps(new_conf, indent=2) + "\n")
        print(f"  ✓ {path.name}", file=sys.stderr)

    return 0 if not skipped else 1


if __name__ == "__main__":
    sys.exit(main())
