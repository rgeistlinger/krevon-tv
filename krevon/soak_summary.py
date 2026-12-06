"""One-shot soak observability report for Phase 3.5 → prod cutover.

Two run modes:

  Inside the container (signals 1-3 only — `docker logs` not
  reachable from here, so picker fallback section is skipped):
      docker exec krevon-v2test python -m krevon.soak_summary

  On the Synology host (all four signals — DB path is the
  bind-mounted DB on the host filesystem):
      python3 -m krevon.soak_summary \\
          --db /path/to/krevon/runtime/krevon_fluid.db \\
          --container krevon-v2test

Flags:
    --json        machine-parseable instead of markdown
    --db PATH     override DB path (default $KREVON_DB_PATH or
                  /app/runtime/krevon_fluid.db)
    --container N override container name (default $KREVON_CONTAINER
                  or krevon-v2test)

The point: when deciding whether to green-light prod cutover,
the call should be backed by a short trail of daily numbers, not by
"feels fine in the browser." This script aggregates the four signals
that matter:

  1. Schedule health per station (blocks scheduled, off-air count,
     off-air ratio). Big increases day-over-day = something broke.
  2. Override system health (count by station, enabled vs disabled,
     UUID vs legacy-name source_refs). Legacy-name count MUST stay
     0 after Phase 3.5; non-zero = regression.
  3. Tag resolver health (global_tags row count, last write time,
     legacy tag_assignments orphan count). Drift here = data
     drift.
  4. Recent picker-fallback hits (last 24h tail of the container
     log for "falling back to legacy tag_assignments lookup"). Any
     post-Phase-3.5 fallback hit on prod data is a regression — the
     legacy path exists only as a safety net.

Caller is expected to tee the output to a soak log:

    python -m krevon.soak_summary | tee -a /var/log/krevon-soak.log

Phase 3c removes this script along with the legacy tables.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import sqlite3
import subprocess
import sys
from typing import Any, Dict, List, Optional

DEFAULT_DB_PATH = os.environ.get(
    "KREVON_DB_PATH", "/app/runtime/krevon_fluid.db"
)
UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)


# ----------------------------------------------------------------------
# Collectors
# ----------------------------------------------------------------------


def _connect(db_path: str) -> sqlite3.Connection:
    if not os.path.exists(db_path):
        raise FileNotFoundError(f"DB not found: {db_path}")
    return sqlite3.connect(db_path)


def collect_schedule_health(c: sqlite3.Connection) -> Dict[str, Any]:
    """Per-station block counts + off-air ratio.

    Off-air = block whose plan_json's first feature item path is empty
    or whose title is the literal "Off Air" sentinel. We use both
    signals because some early code paths set one but not the other.
    """
    rows = c.execute(
        """
        SELECT station,
               COUNT(*) AS total,
               SUM(CASE
                     WHEN title = 'Off Air' THEN 1
                     WHEN plan_json IS NULL OR plan_json = '' OR plan_json = '[]'
                          THEN 1
                     ELSE 0
                   END) AS offair,
               MIN(start_time) AS first_block,
               MAX(start_time) AS last_block
          FROM liquid_blocks
         GROUP BY station
         ORDER BY station
        """
    ).fetchall()
    out = []
    for st, total, offair, first, last in rows:
        ratio = (offair / total) if total else 0
        out.append({
            "station": st,
            "total": total,
            "offair": offair or 0,
            "offair_ratio": round(ratio, 4),
            "window_start": first,
            "window_end": last,
        })
    return {"per_station": out, "total_blocks": sum(r["total"] for r in out),
            "total_offair": sum(r["offair"] for r in out)}


def collect_override_health(c: sqlite3.Connection) -> Dict[str, Any]:
    """Per-station override counts split by source_ref shape (UUID vs
    legacy name) and enabled state."""
    rows = c.execute(
        """SELECT station_name, source_ref, enabled
             FROM station_slot_overrides"""
    ).fetchall()
    by_station: Dict[str, Dict[str, int]] = {}
    legacy_refs: List[str] = []
    for station, source_ref, enabled in rows:
        b = by_station.setdefault(
            station, {"uuid": 0, "legacy_name": 0, "enabled": 0,
                      "disabled": 0}
        )
        if source_ref and UUID_RE.match(source_ref):
            b["uuid"] += 1
        else:
            b["legacy_name"] += 1
            if source_ref:
                legacy_refs.append(source_ref)
        if enabled:
            b["enabled"] += 1
        else:
            b["disabled"] += 1
    return {
        "total": len(rows),
        "uuid_refs": sum(b["uuid"] for b in by_station.values()),
        "legacy_name_refs": sum(b["legacy_name"] for b in by_station.values()),
        "by_station": by_station,
        "legacy_ref_samples": legacy_refs[:10],
    }


def collect_tag_health(c: sqlite3.Connection) -> Dict[str, Any]:
    """Global_tags vs legacy tag_assignments inventory."""
    gt_total = c.execute("SELECT COUNT(*) FROM global_tags").fetchone()[0]
    gt_genre = c.execute(
        "SELECT COUNT(*) FROM global_tags WHERE is_genre = 1"
    ).fetchone()[0]
    gt_system = c.execute(
        "SELECT COUNT(*) FROM global_tags WHERE is_system = 1"
    ).fetchone()[0]
    gt_last_write = c.execute(
        "SELECT MAX(updated_at) FROM global_tags"
    ).fetchone()[0]

    # Legacy
    legacy_tags = 0
    legacy_assigns = 0
    try:
        legacy_tags = c.execute("SELECT COUNT(*) FROM tags").fetchone()[0]
    except sqlite3.OperationalError:
        pass
    try:
        legacy_assigns = c.execute(
            "SELECT COUNT(*) FROM tag_assignments"
        ).fetchone()[0]
    except sqlite3.OperationalError:
        pass

    return {
        "global_tags": {
            "total": gt_total,
            "genre": gt_genre,
            "system": gt_system,
            "custom": gt_total - gt_genre - gt_system,
            "last_write": gt_last_write,
        },
        "legacy_orphans": {
            "tags": legacy_tags,
            "tag_assignments": legacy_assigns,
        },
    }


def collect_phase6a_fallback_health(c: sqlite3.Connection) -> Dict[str, Any]:
    """Phase 6a §11 fallback content tag firing health.

    Reads the schedule_decisions audit table — each fallback fire
    writes a 'fallback_pool_pick' row with details_json containing
    the picked path. Surfaces total fires, fires per station, and
    show diversity (top picked shows). A healthy soak day shows
    fallback firing ONLY at unauthored gaps (system-caused
    off-air sites) and produces variety across multiple shows.

    Numbers are counted across the full schedule_decisions history
    so per-day cadence comes from re-running this script daily and
    diffing snapshots. (A 'since timestamp' arg could be added but
    daily snapshots + diffs is operationally simpler than time-
    bucketing here.)
    """
    rows = c.execute(
        "SELECT station, details_json FROM schedule_decisions "
        " WHERE decision_kind = 'fallback_pool_pick'"
    ).fetchall()
    by_station: Dict[str, int] = {}
    by_show: Dict[str, int] = {}
    total = 0
    for station, details in rows:
        total += 1
        by_station[station] = by_station.get(station, 0) + 1
        # Show name extracted from candidate_path. The path looks
        # like 'media/TV Shows/<Show_Name>/...' so we walk to the
        # segment after 'TV Shows'. Falls back to '<other>' for
        # paths that don't match the convention (e.g. movies in
        # the fallback pool).
        try:
            d = json.loads(details) if details else {}
        except (ValueError, TypeError):
            d = {}
        path = d.get("candidate_path") or ""
        parts = path.split("/")
        show = "<other>"
        if "TV Shows" in parts:
            idx = parts.index("TV Shows")
            if idx + 1 < len(parts):
                show = parts[idx + 1]
        by_show[show] = by_show.get(show, 0) + 1

    # Top-N show distribution for the report — too long otherwise.
    top_shows = sorted(by_show.items(), key=lambda kv: -kv[1])[:10]
    return {
        "total_fires": total,
        "by_station": by_station,
        "by_show_top10": top_shows,
        "show_count": len(by_show),
    }


def collect_picker_fallback_hits(
    container: Optional[str] = None,
    since: str = "24h",
) -> Dict[str, Any]:
    """Tail container logs for picker legacy-fallback log lines.

    Best-effort: returns ``{"available": False, ...}`` if docker isn't
    reachable (e.g. running this script outside the container)."""
    if container is None:
        container = os.environ.get("KREVON_CONTAINER", "krevon-v2test")
    needle = "falling back to legacy tag_assignments lookup"
    try:
        # `docker logs --since` understands "24h" / "1h" / "30m"
        out = subprocess.check_output(
            ["docker", "logs", "--since", since, container],
            stderr=subprocess.STDOUT,
            timeout=15,
        ).decode("utf-8", "replace")
    except (subprocess.SubprocessError, FileNotFoundError) as e:
        return {"available": False, "reason": str(e)[:200]}
    lines = [ln for ln in out.splitlines() if needle in ln]
    return {
        "available": True,
        "since": since,
        "container": container,
        "fallback_hits": len(lines),
        "samples": lines[:5],
    }


# ----------------------------------------------------------------------
# Renderers
# ----------------------------------------------------------------------


def render_markdown(data: Dict[str, Any]) -> str:
    ts = data["timestamp"]
    lines: List[str] = []
    P = lines.append

    P(f"# Krevon soak summary — {ts}")
    P("")
    P(f"DB: `{data['db_path']}`")
    P("")

    # ---- 1. Schedule health ----
    sh = data["schedule"]
    P("## 1. Schedule health")
    P("")
    P(f"Total blocks: **{sh['total_blocks']}** "
      f"({sh['total_offair']} off-air = "
      f"{(sh['total_offair']/sh['total_blocks']*100 if sh['total_blocks'] else 0):.2f}%)")
    P("")
    P("| Station | Blocks | Off-air | Ratio | Window |")
    P("|---|---:|---:|---:|---|")
    for r in sh["per_station"]:
        win = ""
        if r["window_start"] and r["window_end"]:
            win = f"{r['window_start'][:10]} → {r['window_end'][:10]}"
        P(f"| {r['station']} | {r['total']} | {r['offair']} | "
          f"{r['offair_ratio']*100:.2f}% | {win} |")
    P("")

    # ---- 2. Override health ----
    oh = data["overrides"]
    P("## 2. Override system health")
    P("")
    legacy_warn = " ⚠️ REGRESSION" if oh["legacy_name_refs"] else ""
    P(f"Total overrides: **{oh['total']}** "
      f"({oh['uuid_refs']} UUID, {oh['legacy_name_refs']} legacy-name{legacy_warn})")
    P("")
    if oh["legacy_name_refs"]:
        P(f"**Legacy name refs found** (Phase 3.5 should have rewritten "
          f"all of these to UUIDs): "
          f"{', '.join(repr(s) for s in oh['legacy_ref_samples'])}")
        P("")
    P("| Station | UUID | Legacy | Enabled | Disabled |")
    P("|---|---:|---:|---:|---:|")
    for st in sorted(oh["by_station"]):
        b = oh["by_station"][st]
        P(f"| {st} | {b['uuid']} | {b['legacy_name']} | "
          f"{b['enabled']} | {b['disabled']} |")
    P("")

    # ---- 3. Tag inventory ----
    th = data["tags"]
    g = th["global_tags"]
    leg = th["legacy_orphans"]
    P("## 3. Tag inventory")
    P("")
    P(f"global_tags: **{g['total']}** "
      f"({g['genre']} genre, {g['system']} system, {g['custom']} custom). "
      f"Last write: `{g['last_write']}`")
    P(f"Legacy orphans (Phase 3c will drop): "
      f"`tags`={leg['tags']}, `tag_assignments`={leg['tag_assignments']}")
    P("")

    # ---- 4. Phase 6a §11 fallback content tag firing ----
    fbh = data["phase6a_fallback"]
    P("## 4. Phase 6a fallback content tag firings")
    P("")
    P(f"Total fires across audit history: **{fbh['total_fires']}**  "
      f"(distinct shows picked: {fbh['show_count']})")
    if fbh["total_fires"]:
        P("")
        P("| Station | Fires |")
        P("|---|---:|")
        for st, n in sorted(fbh["by_station"].items(),
                            key=lambda kv: -kv[1]):
            P(f"| {st} | {n} |")
        P("")
        P("Top shows picked from fallback pool (top 10):")
        P("")
        P("| Show | Fires |")
        P("|---|---:|")
        for show, n in fbh["by_show_top10"]:
            P(f"| {show} | {n} |")
    else:
        P("")
        P("_No fallback fires recorded. This is correct when "
          "`fallback_tag_id` is unset on every station and on "
          "main_config (legacy off-air behavior). It's a "
          "regression signal once you've configured a fallback "
          "and re-generated schedules._")
    P("")

    # ---- 5. Picker fallback ----
    pf = data["picker_fallback"]
    P("## 5. Picker legacy-fallback hits")
    P("")
    if not pf.get("available"):
        P(f"_Container logs unavailable: {pf.get('reason','')}_")
    else:
        warn = " ⚠️ REGRESSION" if pf["fallback_hits"] else " ✓"
        P(f"Last {pf['since']} on `{pf['container']}`: "
          f"**{pf['fallback_hits']}** legacy-fallback hits{warn}")
        if pf["fallback_hits"]:
            P("")
            P("Samples:")
            for s in pf["samples"]:
                P(f"  - `{s[:200]}`")
    P("")

    # ---- Verdict ----
    P("## Verdict")
    P("")
    bad = []
    if oh["legacy_name_refs"]:
        bad.append(f"{oh['legacy_name_refs']} legacy-name override refs")
    if pf.get("available") and pf.get("fallback_hits"):
        bad.append(f"{pf['fallback_hits']} picker fallback hits")
    if bad:
        P(f"**NOT GREEN**: {', '.join(bad)}. Investigate before "
          f"considering prod cutover.")
    else:
        P("**Green**: no UUID-side regressions detected. Continue soak; "
          "next snapshot tomorrow.")
    P("")
    return "\n".join(lines)


# ----------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------


def collect_all(db_path: str, container: Optional[str]) -> Dict[str, Any]:
    with _connect(db_path) as c:
        return {
            "timestamp": _dt.datetime.now().isoformat(timespec="seconds"),
            "db_path": db_path,
            "schedule": collect_schedule_health(c),
            "overrides": collect_override_health(c),
            "tags": collect_tag_health(c),
            "phase6a_fallback": collect_phase6a_fallback_health(c),
            "picker_fallback": collect_picker_fallback_hits(
                container=container
            ),
        }


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description="Phase-3.5 soak observability snapshot.",
    )
    ap.add_argument("--db", default=DEFAULT_DB_PATH,
                    help=f"Path to krevon_fluid.db (default {DEFAULT_DB_PATH})")
    ap.add_argument("--json", action="store_true",
                    help="Emit JSON instead of markdown.")
    ap.add_argument("--container",
                    help="Docker container name for log inspection "
                         "(default $KREVON_CONTAINER or krevon-v2test).")
    args = ap.parse_args(argv)

    data = collect_all(args.db, args.container)
    if args.json:
        json.dump(data, sys.stdout, indent=2, default=str)
        sys.stdout.write("\n")
    else:
        sys.stdout.write(render_markdown(data))
    # Exit non-zero when something needs attention so cron/CI can
    # alert on the boolean directly.
    bad = (
        data["overrides"]["legacy_name_refs"] > 0
        or (data["picker_fallback"].get("available")
            and data["picker_fallback"].get("fallback_hits", 0) > 0)
    )
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
