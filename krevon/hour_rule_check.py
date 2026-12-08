"""The hour rule, checked against the schedule itself.

2026-10-03: an hour-long show must never start on the half hour mark
unless the user authored it that way; the system must never cause
that — movies too. The generator enforces it (scheduler_v2: a :30
fill chunk with only hour-class content hands the half hour to the
fallback pool). This is the independent check: a regression put 49
hour-long shows a week on the half hour on Random TV and nothing flagged
it — it was caught by eye a day later.

A violation is an upcoming block that
  * holds hour-class content (more than HALF_HOUR_CLASS_SECONDS of
    feature — a show, a movie, or a stack), and
  * starts off the hour, and
  * was not AUTHORED there: an appointment (slot rule) or a hand-made
    one-time change that itself starts at that time is the user's call.

Blocks laid down before the rule shipped are reported as one
informational line per station (they clear at the next regen); anything
generated after it is a real finding.
"""
from __future__ import annotations

import json
from collections import defaultdict
from typing import Any, Dict, List

#: When the hour rule went live. A block is "generated after the rule"
#: by its schedule DECISION row's created_at (SQLite CURRENT_TIMESTAMP,
#: UTC) — written only by generation. liquid_blocks.last_modified_at is
#: not safe for this: the generator stamps it in local time, and the
#: nightly retitle used to re-stamp it in UTC, which made four pre-rule
#: blocks read as fresh violations (2026-10-04). It is the fallback for
#: a block with no decision row, compared in local time.
HOUR_RULE_SINCE_UTC = "2026-10-04 00:22:00"
HOUR_RULE_SINCE = "2026-10-03 20:22:00"
HALF_HOUR_CLASS_SECONDS = 35 * 60

ISSUE = "hour-long program starts on the half hour"
OLDER = ("hour-long programs on the half hour in schedule generated "
         "before the hour rule — clears at regen (info)")


def _feature_seconds(plan_json: str) -> float:
    try:
        plan = json.loads(plan_json or "[]")
    except ValueError:
        return 0.0
    return sum(float(e.get("duration") or 0) for e in plan
               if isinstance(e, dict)
               and e.get("content_type") in (None, "feature"))


def _off_grid_stations() -> set:
    """Stations whose blocks aren't on the half-hour grid at all
    (playlist stations: one block per video; back-to-back stations:
    episodes one after another)."""
    try:
        from krevon import commercials_mode
        from krevon.station_manager import StationManager
        return {s.get("network_name") for s in StationManager().stations
                if (s.get("network_type") or "standard") != "standard"
                or commercials_mode.is_back_to_back(s)}
    except Exception:  # noqa: BLE001
        return set()


def violations(conn) -> List[Dict[str, Any]]:
    """Upcoming blocks that break the rule, oldest first."""
    try:
        rows = conn.execute(
            "SELECT b.station, b.start_time, b.title, b.plan_json, "
            "       b.last_modified_at, o.id, o.rule_uuid, o.start_time, "
            "       r.kind, "
            "       (SELECT d.created_at FROM schedule_decisions d "
            "         WHERE d.id = b.decision_id) "
            "FROM liquid_blocks b "
            "LEFT JOIN station_slot_overrides o ON o.id = b.override_id "
            "LEFT JOIN programming_rules r ON r.uuid = o.rule_uuid "
            "WHERE b.end_time > datetime('now', 'localtime') "
            "AND b.liquid_type = 'LiquidBlock' "
            "AND substr(b.start_time, 15, 2) != '00' "
            "ORDER BY b.start_time").fetchall()
    except Exception:  # noqa: BLE001 — tables absent (fresh install)
        return []
    playlists = _off_grid_stations()
    out = []
    for (station, start, title, pj, modified, oid, rule_uuid, ostart,
         kind, decided) in rows:
        if station in playlists:
            continue
        secs = _feature_seconds(pj)
        if secs <= HALF_HOUR_CLASS_SECONDS:
            continue
        # Authored there: an appointment or a hand-made change whose own
        # start is this block's start.
        if oid is not None and (kind == "slot" or rule_uuid is None) \
                and (ostart or "") == str(start)[11:16]:
            continue
        out.append({
            "station": station, "start_time": str(start),
            "title": title or "?", "minutes": round(secs / 60),
            "after_rule": (
                str(decided)[:19].replace("T", " ") >= HOUR_RULE_SINCE_UTC
                if decided else
                str(modified or "")[:19].replace("T", " ") >= HOUR_RULE_SINCE),
        })
    return out


def findings(conn) -> Dict[str, List[str]]:
    """Health-page findings: one line per post-rule violation, one
    summary line per station for older schedule."""
    F: Dict[str, List[str]] = {}
    older: Dict[str, int] = defaultdict(int)
    for v in violations(conn):
        if v["after_rule"]:
            F.setdefault(ISSUE, []).append(
                f"{v['station']} {v['start_time'][5:16]} — "
                f"{v['title']} ({v['minutes']} min)")
        else:
            older[v["station"]] += 1
    if older:
        F[OLDER] = [f"{st}: {n}" for st, n in sorted(older.items())]
    return F
