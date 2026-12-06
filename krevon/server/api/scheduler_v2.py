"""Scheduler V2 admin endpoints.

Operator-facing read-only views into V2's audit log + protection
state. Lets the operator answer questions like:

  - "Why was Macgyver cancelled this week?"
  - "Which sequences have active cancellation protection?"
  - "What forward-cancel decisions did the scheduler make today?"

Without the operator having to poke at the SQLite db directly.

All endpoints under /v2/... are master-only (the player nodes
don't author schedules; this is admin territory).
"""

from __future__ import annotations

import datetime
import json
import logging
from typing import Optional

from fastapi import APIRouter, Depends, Query

from krevon.auth import require_admin

_log = logging.getLogger("Krevon.scheduler_v2.api")

router = APIRouter(prefix="/v2", tags=["scheduler_v2"])


# ============================================================
# /v2/decisions — recent schedule_decisions audit rows
# ============================================================

@router.get("/decisions")
def list_decisions(
    station: Optional[str] = Query(
        None, description="Filter to one station (default: all)"
    ),
    limit: int = Query(100, ge=1, le=1000),
    decision_kind: Optional[str] = Query(
        None,
        description=(
            "Filter to one DecisionKind value (e.g. forward_cancel, "
            "bleed, backward_absorption, sizing_stack, "
            "protection_set, protection_broken, multi_slot_consume, "
            "random_fill)."
        ),
    ),
    since: Optional[str] = Query(
        None,
        description=(
            "ISO8601 datetime — only decisions for slot_start >= this. "
            "Default: all-time, newest first."
        ),
    ),
):
    """List recent V2 schedule_decisions rows. Master-only.

    Each row captures one non-trivial scheduling decision the V2
    generator made: a forward cancel, a bleed, a stack, a backward
    absorption, etc. Rows are anchored to the slot_start time the
    decision applies to and include a human-readable rationale +
    structured details_json for programmatic consumers.
    """
    from krevon.server.api.role_guard import require_master
    require_master()
    from krevon.liquid_io import LiquidIO
    from krevon.db_util import connect_db

    where_parts = []
    params: list = []
    if station:
        where_parts.append("station = ?")
        params.append(station)
    if decision_kind:
        where_parts.append("decision_kind = ?")
        params.append(decision_kind)
    if since:
        where_parts.append("slot_start >= ?")
        params.append(since)
    where_sql = (" WHERE " + " AND ".join(where_parts)) if where_parts else ""

    out = []
    with connect_db(LiquidIO().db_path) as conn:
        cur = conn.cursor()
        # Probe — schedule_decisions table may not exist on
        # pre-V2-migration databases.
        cur.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name='schedule_decisions'"
        )
        if cur.fetchone() is None:
            cur.close()
            return {
                "decisions": [],
                "ok": True,
                "note": (
                    "schedule_decisions table not present yet — "
                    "this server hasn't run the V2 schema migration. "
                    "Try restarting after Phase 1+ deploys."
                ),
            }

        cur.execute(
            f"SELECT id, station, slot_start, decision_kind, "
            f"rationale, details_json, created_at "
            f"FROM schedule_decisions{where_sql} "
            f"ORDER BY slot_start DESC, id DESC LIMIT ?",
            (*params, limit),
        )
        for r in cur.fetchall():
            try:
                details = json.loads(r[5]) if r[5] else None
            except Exception:
                details = None
            out.append({
                "id": r[0],
                "station": r[1],
                "slot_start": r[2],
                "decision_kind": r[3],
                "rationale": r[4],
                "details": details,
                "created_at": r[6],
            })
        cur.close()

    return {
        "decisions": out,
        "count": len(out),
        "filtered_by": {
            "station": station,
            "decision_kind": decision_kind,
            "since": since,
            "limit": limit,
        },
        "ok": True,
    }


# ============================================================
# /v2/decisions/at — decisions for a specific slot ("Why is X scheduled?")
# ============================================================

@router.get("/decisions/at")
def decisions_at_slot(
    station: str = Query(...),
    slot_start: str = Query(
        ...,
        description="ISO8601 datetime of the slot to inspect",
    ),
):
    """Return all decisions applying to a single slot. Used by the
    operator UI's 'Why is X scheduled?' click-on-block view."""
    from krevon.server.api.role_guard import require_master
    require_master()
    from krevon.liquid_io import LiquidIO
    from krevon.db_util import connect_db

    out = []
    with connect_db(LiquidIO().db_path) as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name='schedule_decisions'"
        )
        if cur.fetchone() is None:
            cur.close()
            return {"decisions": [], "ok": True, "note": "no V2 schema yet"}

        cur.execute(
            "SELECT id, decision_kind, rationale, details_json, created_at "
            "FROM schedule_decisions "
            "WHERE station = ? AND slot_start = ? "
            "ORDER BY id ASC",
            (station, slot_start),
        )
        for r in cur.fetchall():
            try:
                details = json.loads(r[3]) if r[3] else None
            except Exception:
                details = None
            out.append({
                "id": r[0],
                "decision_kind": r[1],
                "rationale": r[2],
                "details": details,
                "created_at": r[4],
            })
        cur.close()

    return {
        "station": station,
        "slot_start": slot_start,
        "decisions": out,
        "count": len(out),
        "ok": True,
    }


# ============================================================
# /v2/protections — active cancellation protections (Q5)
# ============================================================

@router.get("/protections")
def list_protections(
    station: Optional[str] = Query(None),
):
    """List sequences with active cancellation protection.

    Active protection means the sequence had its currently-up
    episode cancelled in a prior generation, and that ep is now
    flagged so the next regen pass can't cancel it again. Clears
    when the protected ep finally airs.

    Rows here represent 'an episode is queued for next-airing
    protection' — useful for operators wanting visibility into
    what V2 is protecting.
    """
    from krevon.server.api.role_guard import require_master
    require_master()
    from krevon.liquid_io import LiquidIO
    from krevon.db_util import connect_db

    out = []
    with connect_db(LiquidIO().db_path) as conn:
        cur = conn.cursor()
        # Probe column existence
        cur.execute("PRAGMA table_info(named_sequence)")
        cols = {row[1] for row in cur.fetchall()}
        if "cancellation_protected_realpath" not in cols:
            cur.close()
            return {
                "protections": [],
                "ok": True,
                "note": (
                    "cancellation_protected_realpath column not "
                    "present — V2 Phase 6.1 migration hasn't run yet."
                ),
            }

        params: list = []
        where = "WHERE cancellation_protected_realpath IS NOT NULL"
        if station:
            where += " AND station = ?"
            params.append(station)

        cur.execute(
            f"SELECT station, sequence_name, tag_path, "
            f"cancellation_protected_realpath "
            f"FROM named_sequence {where} ORDER BY station, sequence_name",
            params,
        )
        for r in cur.fetchall():
            out.append({
                "station": r[0],
                "sequence_name": r[1],
                "tag_path": r[2],
                "protected_realpath": r[3],
            })
        cur.close()

    return {
        "protections": out,
        "count": len(out),
        "ok": True,
    }


# ============================================================
# /v2/protections/clear — operator manual-clear escape hatch
# ============================================================

@router.post("/protections/clear", dependencies=[Depends(require_admin)])
def clear_protection(
    station: str = Query(...),
    sequence_name: str = Query(...),
    tag_path: str = Query(...),
):
    """Operator escape hatch: manually clear a sequence's active
    protection. Useful if the protected episode was deleted from
    the catalog or operator wants to force a different schedule.

    Generally not needed — protections clear automatically when
    the protected ep airs. But operators sometimes need to
    intervene.
    """
    from krevon.server.api.role_guard import require_master
    require_master()
    from krevon.sequence_io import SequenceIO

    sio = SequenceIO()
    before = sio.get_protected_realpath(
        station_name=station,
        sequence_name=sequence_name,
        tag_path=tag_path,
    )
    if before is None:
        return {
            "ok": True,
            "cleared": False,
            "note": "no protection was set on this sequence",
        }
    sio.set_protected_realpath(
        station_name=station,
        sequence_name=sequence_name,
        tag_path=tag_path,
        realpath=None,
    )
    _log.info(
        "operator manually cleared V2 protection: %s/%s/%s "
        "(was protecting realpath=%s)",
        station, sequence_name, tag_path, before,
    )
    return {
        "ok": True,
        "cleared": True,
        "previously_protected_realpath": before,
    }
