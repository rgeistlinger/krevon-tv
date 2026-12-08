"""Schedule integrity audit.

Walks every block for one (or every) station and reports any drift from
the contract locked in 2026-05-03:

  * Grid-aligned: every block.start_time and block.end_time lands on
    the station's schedule_increment grid (minute % increment == 0,
    seconds and microseconds zero).
  * Continuous: for any two adjacent blocks (sorted by start_time),
    block[N].end_time == block[N+1].start_time. No gap, no overlap.
  * Plan-duration matches slot: sum(plan[*].duration) ≈
    block.end_time - block.start_time, within ±5s tolerance for
    accumulated float math.
  * Sequence content valid: for any block whose sequence_key is set,
    its content_json dbid resolves to a library_entries row whose
    realpath is in the named_sequence's episode list. Catches the
    cross-show contamination bug class that hit Crime 2026-05-03.

Three integration points:
  1. End of LiquidSchedule.generate_range — log loud warning per issue
     immediately after generation. Does NOT auto-rollback (don't mask
     the bug).
  2. Boot-time in headless_server lifespan — scan every standard/loop
     station once at startup. Log inherited drift from any previous
     code version.
  3. Admin endpoint POST /system/schedule-integrity-check returning
     a JSON report so a "Verify schedule integrity" button can wire up
     to it later.

Returns structured findings rather than raising — callers decide what
to do (log + continue, refuse to write, regen, etc).
"""

from __future__ import annotations

import datetime
import json
import logging
from typing import Any, Dict, List, Optional

from krevon.dst_utils import real_seconds


_log = logging.getLogger("Krevon.schedule_integrity")

PLAN_DURATION_TOLERANCE_SECS = 5.0

# Small overlaps at block boundaries are EXPECTED — they happen when
# a generation's final block bleeds past its end_dt and a subsequent
# pass's first block continues from `MAX(end_time)` (the bled
# position). In normal sequential flow these are the seams that keep
# the schedule contiguous across regen boundaries WITHOUT off-air
# gaps at midnight. They only surface as visible "overlap" in the
# integrity check when a partial regen lands surviving content past
# its `end_dt` — exactly the wipe-and-regen test pattern.
#
# Set just under one short-form video duration so an actual bug
# (e.g. multi-block re-scheduling that double-writes a slot) still
# trips the alarm while normal seam-bleeds stay quiet.
OVERLAP_BLEED_TOLERANCE_SECS = 60.0


def audit_schedule_integrity(
    station_name: Optional[str] = None,
    since: Optional[datetime.datetime] = None,
) -> Dict[str, Any]:
    """Audit schedule integrity. If station_name is None, audit every
    station with _has_schedule. Returns:

        {
          "stations": [
            {
              "station": str,
              "block_count": int,
              "ok": bool,
              "issues": [
                {"type": "off_grid_start"|"off_grid_end"|"gap"|"overlap"
                          |"plan_duration_mismatch"|"sequence_content_mismatch",
                 "block_id": int, ...details },
                ...
              ]
            },
            ...
          ],
          "ok": bool,            # overall — true iff every station ok
          "checked_at": iso_str,
        }
    """
    from krevon.station_manager import StationManager
    from krevon.liquid_io import LiquidIO
    from krevon.sequence_io import SequenceIO
    from krevon.db_util import connect_db

    sio = SequenceIO()
    sm = StationManager()
    if station_name:
        stations = [s for s in sm.stations if s.get("network_name") == station_name]
    else:
        stations = [
            s for s in sm.stations
            if s.get("_has_schedule")
            and s.get("network_type") not in ("guide", "streaming")
        ]

    overall_report: Dict[str, Any] = {
        "stations": [],
        "ok": True,
        "checked_at": datetime.datetime.now().isoformat(timespec="seconds"),
    }

    with connect_db(LiquidIO().db_path) as conn:
        for sc in stations:
            station = sc["network_name"]
            increment = int(sc.get("schedule_increment") or 30)
            # Playlist stations have intentionally variable-length
            # blocks (each block = one video, duration = video length).
            # The off_grid_* checks would fire on every block. Skip
            # grid alignment for them but still run continuity +
            # plan-duration checks.
            # Back-to-back stations (no commercials, episodes back to
            # back) are off the grid by design, like playlists.
            from krevon import commercials_mode as _cm
            grid_aligned = ((sc.get("network_type") or "").lower() != "playlist"
                            and not _cm.is_back_to_back(sc))
            is_v2 = str(sc.get("scheduler_version", "v1")).lower() == "v2"
            station_report = _audit_one_station(
                conn, station, increment, sio,
                check_grid=grid_aligned,
                check_v2=is_v2,
                station_conf=sc,
                since=since,
            )
            overall_report["stations"].append(station_report)
            if not station_report["ok"]:
                overall_report["ok"] = False
    return overall_report


def _audit_one_station(conn, station: str, increment: int,
                       sio, check_grid: bool = True,
                       check_v2: bool = False,
                       station_conf: Optional[dict] = None,
                       since: Optional[datetime.datetime] = None,
                       ) -> Dict[str, Any]:
    """Walk one station's blocks. Accepts an open db connection so
    callers can batch.

    `since`: only audit blocks ENDING after this datetime. The boot
    audit passes now — its job is "is the upcoming schedule sound",
    not re-warning forever about already-aired history a fixed code
    version can't change (2026-09-27: past dead-air blocks kept
    tripping WARNINGs at every boot after the schedules were healed).
    The manual POST /system/schedule-integrity-check keeps the
    full-history default for forensics.

    `check_v2`: when True, runs extended invariants from
    KREVON_SCHEDULER_V2.md §10 Q7:
      - Every block has block_kind populated
      - decision_id (when set) resolves to a real schedule_decisions row
      - block_kind=stack content_json is a multi-entry list
      - block_kind=stack respects 2-min commercial floor (Q6 sanity)
      - Sequences with cancellation_protected_realpath set are
        flagged for operator review (Q5 stall warning)
    """
    issues: List[Dict[str, Any]] = []
    # V2 schema columns may not exist on stations that haven't yet
    # been touched by V2; probe.
    cur = conn.cursor()
    cur.execute("PRAGMA table_info(liquid_blocks)")
    v2_cols_present = {row[1] for row in cur.fetchall()}
    has_v2_schema = (
        "block_kind" in v2_cols_present
        and "decision_id" in v2_cols_present
    )
    cur.close()

    # Phase 10D / Lock D §15.4: invariant #8 — tag metadata coverage.
    # For V2 stations, every authored day_block tag must have a row
    # in tag_metadata, else the next regen will produce off-air pads
    # for that tag's blocks. Warn-severity (not error): past blocks
    # are immutable per Q9; this warns the operator to fix tags
    # before the next regen so future blocks fill correctly.
    #
    # Only fires when check_v2=True AND station_conf is provided
    # (otherwise we can't see the day_block authoring).
    if check_v2 and station_conf is not None:
        try:
            from krevon.tag_metadata_io import TagMetadataIO
            from krevon.schedule_grid import (
                authored_tags_requiring_duration,
            )
            duration_map = TagMetadataIO().get_duration_map()
            # SINGLE SOURCE OF TRUTH (shared with the V2 generation
            # preflight) for which authored tags genuinely need a
            # normal_duration_minutes row. A span_cells cell is block-
            # driven, and a standalone single cell defaults to one cell
            # at runtime — only a continuation-chain HEAD is sized from
            # the tag duration. Using the shared helper guarantees boot +
            # regen can never disagree (their drift is exactly what
            # wedged the Random TV channel: the preflight got fixed, this
            # mirror didn't).
            needs_duration = authored_tags_requiring_duration(station_conf)
            for tag in sorted(needs_duration):
                if tag not in duration_map:
                    issues.append({
                        "type": "missing_tag_metadata",
                        "tag": tag,
                        "severity": "warn",
                        "rationale": (
                            f"tag {tag!r} is a continuation-chain head on "
                            f"station {station!r} with no normal_duration_"
                            f"minutes set, so its multi-cell span can't be "
                            f"sized. Set a duration or author span_cells."
                        ),
                    })
        except Exception as e:  # noqa: BLE001
            # Don't let audit errors crash the rest of the integrity
            # check. tag_metadata table may not exist on legacy rigs.
            issues.append({
                "type": "tag_metadata_audit_skipped",
                "reason": str(e),
                "severity": "info",
            })

    cur = conn.cursor()
    since_sql = " AND end_time > ?" if since is not None else ""
    since_args = ((since.isoformat(sep=" ", timespec="seconds"),)
                  if since is not None else ())
    if has_v2_schema:
        cur.execute(
            "SELECT id, start_time, end_time, content_json, sequence_key, "
            "plan_json, block_kind, slot_count, decision_id "
            "FROM liquid_blocks WHERE station = ?" + since_sql
            + " ORDER BY start_time",
            (station,) + since_args,
        )
    else:
        cur.execute(
            "SELECT id, start_time, end_time, content_json, sequence_key, "
            "plan_json, NULL, NULL, NULL "
            "FROM liquid_blocks WHERE station = ?" + since_sql
            + " ORDER BY start_time",
            (station,) + since_args,
        )
    rows = cur.fetchall()
    cur.close()

    # Cache sequences for this station
    seq_episodes_cache: Dict[tuple, set] = {}

    prev_end: Optional[datetime.datetime] = None
    for row in rows:
        bid, st_str, et_str, cj, sk_raw, pj, block_kind, slot_count, decision_id = row
        try:
            sdt = datetime.datetime.fromisoformat(st_str)
            edt = datetime.datetime.fromisoformat(et_str)
        except Exception:
            issues.append({
                "type": "unparseable_timestamp",
                "block_id": bid,
                "start_time": st_str,
                "end_time": et_str,
            })
            continue

        # 1. Grid alignment (skip for playlist stations — their
        # variable-length blocks intentionally don't snap to any grid).
        if check_grid:
            if (sdt.minute % increment != 0
                    or sdt.second != 0 or sdt.microsecond != 0):
                issues.append({
                    "type": "off_grid_start",
                    "block_id": bid,
                    "start_time": st_str,
                    "increment": increment,
                })
            if (edt.minute % increment != 0
                    or edt.second != 0 or edt.microsecond != 0):
                issues.append({
                    "type": "off_grid_end",
                    "block_id": bid,
                    "end_time": et_str,
                    "increment": increment,
                })

        # 2. Continuity vs previous block
        if prev_end is not None:
            if sdt < prev_end:
                overlap_secs = (prev_end - sdt).total_seconds()
                # Small overlaps at block boundaries are normal-bleed
                # seams (see OVERLAP_BLEED_TOLERANCE_SECS docstring).
                # Suppress sub-threshold reports — they pollute the
                # warning channel during testing wipe-and-regen and
                # carry no operational meaning at runtime (the player
                # transitions cleanly through the overlap).
                if overlap_secs >= OVERLAP_BLEED_TOLERANCE_SECS:
                    issues.append({
                        "type": "overlap",
                        "block_id": bid,
                        "start_time": st_str,
                        "previous_end": prev_end.isoformat(timespec="seconds"),
                        "overlap_seconds": overlap_secs,
                    })
            elif sdt > prev_end and real_seconds(prev_end, sdt) > 0:
                # Real seconds: on the spring-forward night a block that
                # ends at 02:00 and the next at 03:00 are the same
                # instant (the clock skips that hour), not a gap.
                gap_secs = real_seconds(prev_end, sdt)
                issues.append({
                    "type": "gap",
                    "block_id": bid,
                    "start_time": st_str,
                    "previous_end": prev_end.isoformat(timespec="seconds"),
                    "gap_seconds": gap_secs,
                })
        prev_end = edt

        # 3. Plan duration matches slot.
        # For playlist stations, the plan keeps the video's natural
        # full duration even when the block is truncated to land on
        # an upcoming override boundary. So plan_total > slot_total
        # is expected. Skip the check entirely for playlist; only
        # flag when plan is SHORTER than slot (which would mean the
        # block has empty time at the end — a real bug).
        # Off-air blocks (signoff event, missing-metadata pad) carry
        # an empty plan by design — they're not supposed to play
        # anything. Skip the duration check for them.
        if pj and block_kind != "offair":
            try:
                plan = json.loads(pj)
                plan_total = sum(float(p.get("duration") or 0) for p in plan)
                # Real seconds: a block across the spring-forward gap
                # (01:00-04:00) airs two hours, and its plan is sized so.
                slot_total = real_seconds(sdt, edt)
                if not check_grid:
                    # Playlist: only flag if plan UNDER-fills the slot.
                    delta = plan_total - slot_total
                    bad = delta < -PLAN_DURATION_TOLERANCE_SECS
                else:
                    bad = abs(plan_total - slot_total) > PLAN_DURATION_TOLERANCE_SECS
                if bad:
                    issues.append({
                        "type": "plan_duration_mismatch",
                        "block_id": bid,
                        "slot_seconds": slot_total,
                        "plan_seconds": plan_total,
                        "delta_seconds": plan_total - slot_total,
                    })
            except Exception:
                # Bad plan_json shape — separate issue
                issues.append({
                    "type": "unparseable_plan_json",
                    "block_id": bid,
                })

        # 4. Sequence content cross-check
        if sk_raw:
            try:
                sk = json.loads(sk_raw) if isinstance(sk_raw, str) else sk_raw
            except Exception:
                sk = None
            if isinstance(sk, dict) and sk.get("sequence_name") and sk.get("tag_path"):
                seq_station = sk.get("station_name") or station
                seq_name = sk["sequence_name"]
                tag_path = sk["tag_path"]
                key = (seq_station, seq_name, tag_path)
                # Lazy-cache the sequence's episode realpath set
                if key not in seq_episodes_cache:
                    seq = sio.get_sequence(seq_station, seq_name, tag_path)
                    if seq is None:
                        seq_episodes_cache[key] = set()
                    else:
                        seq_episodes_cache[key] = {
                            ep.fpath for ep in seq.episodes
                        }
                ep_paths = seq_episodes_cache[key]
                # Resolve dbid → realpath
                try:
                    dbids = json.loads(cj) if cj else None
                except Exception:
                    dbids = None
                if isinstance(dbids, list):
                    dbid = dbids[0] if dbids else None
                else:
                    dbid = dbids
                if dbid is not None and ep_paths:
                    cur2 = conn.cursor()
                    cur2.execute(
                        "SELECT realpath FROM library_entries WHERE id=?",
                        (int(dbid),),
                    )
                    r2 = cur2.fetchone()
                    cur2.close()
                    realpath = r2[0] if r2 else None
                    if realpath and realpath not in ep_paths:
                        issues.append({
                            "type": "sequence_content_mismatch",
                            "block_id": bid,
                            "sequence": f"{seq_name}@{tag_path}",
                            "block_realpath": realpath,
                            "note": (
                                "block sequence_key references this sequence "
                                "but its content_json dbid resolves to a file "
                                "not in the sequence's episode list — likely "
                                "cross-show contamination from a stale "
                                "generation"
                            ),
                        })

        # 5. V2-specific checks (only run for stations on
        # scheduler_version='v2' AND when V2 schema columns exist)
        if check_v2 and has_v2_schema:
            # 5a. Every V2-generated block should have block_kind set.
            # Pre-V2 rows have NULL — that's fine. New rows (from V2
            # gen) without block_kind = bug.
            #
            # Heuristic: if last_modified_at (V2-only) is set, the
            # row was written by V2 path → block_kind required.
            if block_kind is None and decision_id is not None:
                issues.append({
                    "type": "v2_missing_block_kind",
                    "block_id": bid,
                    "note": (
                        "row has decision_id but no block_kind — "
                        "V2 generator should always set block_kind"
                    ),
                })

            # 5b. decision_id resolves
            if decision_id is not None:
                cur3 = conn.cursor()
                cur3.execute(
                    "SELECT 1 FROM schedule_decisions WHERE id = ?",
                    (decision_id,),
                )
                if cur3.fetchone() is None:
                    issues.append({
                        "type": "v2_orphan_decision_id",
                        "block_id": bid,
                        "decision_id": decision_id,
                    })
                cur3.close()

            # 5c. Stack sanity (Q6): block_kind=stack content_json
            # should be a multi-entry list.
            if block_kind == "stack":
                try:
                    content = json.loads(cj) if cj else None
                except Exception:
                    content = None
                if not isinstance(content, list) or len(content) < 2:
                    issues.append({
                        "type": "v2_stack_not_multi_content",
                        "block_id": bid,
                        "note": (
                            f"block_kind=stack but content_json is not "
                            f"a multi-entry list (got {type(content).__name__})"
                        ),
                    })

            # 5d. Random fill duration sanity (Q7 #6).
            if block_kind == "random_fill":
                slot_total = (edt - sdt).total_seconds()
                if slot_total <= 0:
                    issues.append({
                        "type": "v2_random_fill_zero_duration",
                        "block_id": bid,
                    })

    # ---- Per-station V2 checks AFTER the row walk ----
    if check_v2 and has_v2_schema and station_conf is not None:
        # 5e. Q5 protection-stall warning. Any sequence on this
        # station with cancellation_protected_realpath set →
        # surface for operator review (the protection IS the warning;
        # if it persists across many regens, operator should look).
        cur4 = conn.cursor()
        try:
            cur4.execute(
                "SELECT sequence_name, tag_path, "
                "cancellation_protected_realpath FROM named_sequence "
                "WHERE station = ? "
                "AND cancellation_protected_realpath IS NOT NULL",
                (station,),
            )
            for r in cur4.fetchall():
                seq_name, tag_path, realpath = r
                issues.append({
                    "type": "v2_protection_active",
                    "sequence": f"{seq_name}@{tag_path}",
                    "protected_realpath": realpath,
                    "severity": "info",
                    "note": (
                        "this sequence has an active cancellation "
                        "protection (set when V2 cancelled this ep "
                        "in a prior regen). Clears when ep airs."
                    ),
                })
        except Exception:
            # cancellation_protected_realpath column may not exist
            # if Phase 6.1 migration hasn't run yet
            pass
        finally:
            cur4.close()

    return {
        "station": station,
        "block_count": len(rows),
        "increment_min": increment,
        "scheduler_version": (
            station_conf.get("scheduler_version", "v1")
            if station_conf else "v1"
        ),
        "ok": len(issues) == 0 or all(
            i.get("severity") == "info" for i in issues
        ),
        "issues": issues,
    }


def log_audit_findings(report: Dict[str, Any], context: str = "") -> None:
    """Log audit findings at appropriate severity. Useful for boot-time
    + post-generate hooks where we want loud warnings without raising."""
    prefix = f"[{context}] " if context else ""
    if report["ok"]:
        _log.info(
            "%sschedule integrity OK across %d station(s) at %s",
            prefix, len(report["stations"]), report["checked_at"],
        )
        return
    for s in report["stations"]:
        if s["ok"]:
            continue
        # Split info-severity items from real warnings. Info items
        # (e.g. v2_protection_active marker) are tracking-only and
        # shouldn't pollute the WARN stream.
        warn_issues = [
            i for i in s["issues"] if i.get("severity") != "info"
        ]
        info_issues = [
            i for i in s["issues"] if i.get("severity") == "info"
        ]
        if warn_issues:
            _log.warning(
                "%sschedule integrity issues for station '%s' (%d block(s)): %d issue(s)",
                prefix, s["station"], s["block_count"],
                len(warn_issues),
            )
            for issue in warn_issues[:5]:
                _log.warning(
                    "%s  %s on block %s: %s",
                    prefix, issue["type"], issue.get("block_id"),
                    {k: v for k, v in issue.items()
                     if k not in ("type", "block_id")},
                )
            if len(warn_issues) > 5:
                _log.warning(
                    "%s  … and %d more issue(s) (full report via "
                    "POST /system/schedule-integrity-check)",
                    prefix, len(warn_issues) - 5,
                )
        for issue in info_issues:
            _log.info(
                "%s  %s for station '%s': %s",
                prefix, issue["type"], s["station"],
                {k: v for k, v in issue.items()
                 if k not in ("type", "severity")},
            )
