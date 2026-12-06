"""Catalog housekeeping — stale `catalog_entries` cleanup post-v1.5.

🪦 **ONE-SHOT MIGRATION (run + retire 2026-05-11).** Prod and v2test
were both swept clean on 2026-05-11 (~68k stale rows removed from
prod, ~similar from v2test). The admin UI button + API endpoint
that drove it have been removed; this CLI lives on as a forensic
tool ("are there any stale catalog_entries rows on this DB?") and
as the canonical record of how the cleanup was done. Sibling pattern
to `global_tags_migration.py`.

Re-runs become relevant ONLY if someone flips a station from
`uses_library: false → true` after the fact and ends up with
populated `catalog_entries` for a now-library station. Unusual but
possible; the dry-run will surface it. The reverse direction is
NOT supported by this tool — flipping library → non-library would
need a different recovery path (re-scan to repopulate
catalog_entries).

After the v1.5 universal-library cutover, the `catalog_entries`
table on every uses_library station retained a frozen snapshot
from BEFORE the cutover — typically 10k+ rows per station that
no live code path reads from (library_entries is the
authoritative source). The visible UI bleed was fixed in commit
`1b75339` (schedule_editor tag-allowlist filter); the underlying
data is what this module cleans up.

SAFETY MODEL
------------
A station is eligible for delete iff `station_config['uses_library']`
is truthy AND the station's `catalog_entries` row count is > 0.
Non-library stations (web channels still consuming catalog_entries
for streams, etc.) are NOT touched.

The audit pass (2026-05-11) confirmed that the playback-critical
read paths (scheduler, picker, NowShowing, airtime credit, library
enrichment, liquid_io block reads) are ALL uses_library-aware and
route through library_entries for these stations. The five
admin/UI surfaces that previously read raw catalog_entries
(get_summary, search_entries, get_entries + /summary/catalogs +
/catalogs/{name}) are now library-aware too via CatalogAPI's
dispatch on `_station_uses_library`. See `catalog_api.py`
companion commit.

CLI (the only remaining entry point — admin UI button + HTTP endpoint
removed 2026-05-11 after the one-shot prod sweep):
    python3 -m krevon.catalog_housekeeping --dry-run
    python3 -m krevon.catalog_housekeeping --commit

Returns / prints per-station summary + a grand total. Idempotent —
re-running with no eligible rows is a no-op.

Spec: backlog/catalog_entries_stale_cleanup.md (2026-05-04).
"""

from __future__ import annotations

import argparse
import logging
import sys
from typing import Optional

from krevon.db_util import connect_db
from krevon.station_manager import StationManager

_l = logging.getLogger("CATALOG_HOUSEKEEPING")


def _count_for_station(
    station_name: str, *, db_path: Optional[str] = None,
) -> int:
    """Number of `catalog_entries` rows belonging to `station_name`."""
    if db_path is None:
        db_path = StationManager().server_conf["db_path"]
    with connect_db(db_path) as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT COUNT(*) FROM catalog_entries WHERE station = ?",
            (station_name,),
        )
        (n,) = cur.fetchone()
    return n


def _delete_for_station(
    station_name: str, *, db_path: Optional[str] = None,
) -> int:
    """Hard-delete every catalog_entries row for the given station.
    Returns the number of rows removed. Single transaction."""
    if db_path is None:
        db_path = StationManager().server_conf["db_path"]
    with connect_db(db_path) as conn:
        cur = conn.cursor()
        cur.execute(
            "DELETE FROM catalog_entries WHERE station = ?",
            (station_name,),
        )
        rowcount = cur.rowcount
        conn.commit()
    return rowcount


def sweep_stale_catalog_entries(
    *,
    dry_run: bool = True,
    station_filter: Optional[str] = None,
    _stations: Optional[list] = None,
    _db_path: Optional[str] = None,
) -> dict:
    """Find (and optionally delete) catalog_entries rows belonging to
    uses_library stations.

    Args:
        dry_run: When True (default), nothing is deleted; the return
            value lists what *would* be deleted. False to commit.
        station_filter: When set, only process this station's
            network_name. None = every uses_library station.

    Returns:
        {
            "dry_run": bool,
            "stations": {
                "<network_name>": {
                    "uses_library": bool,
                    "catalog_count": int,
                    "deletable": bool,   # uses_library AND count > 0
                    "deleted": int,      # 0 in dry_run
                },
                ...
            },
            "total_deletable": int,
            "total_deleted": int,
        }
    """
    if _stations is None:
        _stations = StationManager().stations
    out: dict = {
        "dry_run": dry_run,
        "stations": {},
        "total_deletable": 0,
        "total_deleted": 0,
    }
    for station in _stations:
        name = station.get("network_name")
        if not name:
            continue
        if station_filter and name != station_filter:
            continue
        uses_library = bool(station.get("uses_library"))
        count = _count_for_station(name, db_path=_db_path)
        deletable = uses_library and count > 0
        deleted = 0
        if deletable and not dry_run:
            deleted = _delete_for_station(name, db_path=_db_path)
            _l.info(
                "catalog_entries_deleted station=%s rows=%d",
                name, deleted,
            )
        out["stations"][name] = {
            "uses_library": uses_library,
            "catalog_count": count,
            "deletable": deletable,
            "deleted": deleted,
        }
        if deletable:
            out["total_deletable"] += count
        out["total_deleted"] += deleted
    return out


def _format_report(result: dict) -> str:
    lines = []
    mode = "DRY-RUN" if result["dry_run"] else "COMMIT"
    lines.append(f"=== Stale catalog_entries sweep — {mode} ===\n")
    for name, s in result["stations"].items():
        # Skip uninteresting rows (no rows AND not a candidate).
        if s["catalog_count"] == 0 and not s["uses_library"]:
            continue
        flag = "DELETABLE" if s["deletable"] else "kept"
        why = "" if s["deletable"] else (
            " (non-library — kept by design)" if not s["uses_library"]
            else " (already empty)"
        )
        lines.append(
            f"{name}: uses_library={s['uses_library']} "
            f"catalog_count={s['catalog_count']} "
            f"deleted={s['deleted']} [{flag}]{why}"
        )
    lines.append("")
    lines.append(
        f"TOTAL deletable rows: {result['total_deletable']}    "
        f"TOTAL deleted: {result['total_deleted']}"
    )
    if result["dry_run"] and result["total_deletable"] > 0:
        lines.append("(dry-run — re-run with --commit to delete.)")
    return "\n".join(lines)


def _main() -> int:
    ap = argparse.ArgumentParser(
        prog="python3 -m krevon.catalog_housekeeping",
        description="Find and optionally delete stale catalog_entries rows "
                    "for uses_library stations.",
    )
    g = ap.add_mutually_exclusive_group()
    g.add_argument(
        "--dry-run", action="store_true", default=True,
        help="Report deletable rows but do not delete (default).",
    )
    g.add_argument(
        "--commit", action="store_true",
        help="Actually delete the rows.",
    )
    ap.add_argument(
        "--station", default=None,
        help="Limit to a single station's network_name (default: all).",
    )
    args = ap.parse_args()
    dry_run = not args.commit
    result = sweep_stale_catalog_entries(
        dry_run=dry_run, station_filter=args.station,
    )
    print(_format_report(result))
    return 0


if __name__ == "__main__":
    sys.exit(_main())
