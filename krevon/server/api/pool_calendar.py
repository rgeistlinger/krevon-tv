"""HTTP API for the Commercial Pool Calendar.

Date-bound rules that inject extra commercial pools into every
commercial-airing station. Backing storage in
`krevon/programming/pool_calendar_io.py` (table commercial_pool_rules).

Endpoints:

  GET    /pool-calendar/rules                 list all
  GET    /pool-calendar/rules/active          rules active right now (debug)
  GET    /pool-calendar/rules/{id}            single
  POST   /pool-calendar/rules                 create
  PUT    /pool-calendar/rules/{id}            update
  DELETE /pool-calendar/rules/{id}            delete
  PATCH  /pool-calendar/rules/{id}/enabled    quick toggle

All write endpoints gated by `require_master`. Reads stay open so
player-side debug surfaces can poke around.
"""

from __future__ import annotations

import datetime
import logging

from fastapi import APIRouter, Depends, HTTPException, Request

from krevon.auth import require_admin
from krevon.server.api.role_guard import require_master
from krevon.programming.pool_calendar_io import (
    PoolCalendarIO,
    PoolCalendarValidationError,
)


router = APIRouter(prefix="/pool-calendar", tags=["pool-calendar"])
_log = logging.getLogger("Krevon.pool_calendar_api")


# --------------------------------------------------------------------
# Reads
# --------------------------------------------------------------------


@router.get("/rules")
def list_rules(enabled_only: bool = False):
    """All rules, sorted by name. enabled_only=true filters to
    rules with enabled=1."""
    rules = PoolCalendarIO().list_rules(enabled_only=enabled_only)
    return {"count": len(rules), "rules": rules}


@router.get("/rules/active")
def list_active_rules():
    """Rules whose window contains 'now' (server local time). Useful
    for debug / quick verification — same logic the picker uses at
    each commercial break slot."""
    io = PoolCalendarIO()
    when = datetime.datetime.now()
    active = io.active_rules_at(when)
    bump_themes = io.bump_themes_for(when)
    return {
        "checked_at": when.isoformat(timespec="seconds"),
        "count": len(active),
        "rules": active,
        "pools_unioned": sorted(io.pools_for(when)),
        "bump_themes_active": bump_themes,
    }


@router.get("/rules/{rule_id}")
def get_rule(rule_id: int):
    rule = PoolCalendarIO().get_rule(rule_id)
    if rule is None:
        raise HTTPException(status_code=404, detail=f"No pool calendar rule with id {rule_id}")
    return rule


# --------------------------------------------------------------------
# Writes (require_master)
# --------------------------------------------------------------------


@router.post("/rules", dependencies=[Depends(require_admin)])
async def create_rule(request: Request):
    """Create a new pool calendar rule.

    Body shape (annual mode):
      {
        "name": "Christmas",
        "mode": "annual",
        "start_month": 12, "start_day": 15,
        "end_month": 1,    "end_day": 5,
        "pools": ["holidays"],
        "enabled": true,
        "notes": "Holiday spots Dec 15 \u2013 Jan 5"
      }

    Body shape (date_range mode):
      {
        "name": "Super Bowl 2026",
        "mode": "date_range",
        "start_date": "2026-02-08",
        "end_date":   "2026-02-08",
        "pools": ["sports"],
        "enabled": true
      }

    Bump rule (additive):
      {
        "name": "Holiday Bumps",
        "pool_type": "bump",
        "mode": "annual",
        "start_month": 12, "start_day": 15,
        "end_month": 1,    "end_day": 5,
        "bump_theme": "holiday",
        "behavior": "add"
      }

    Bump rule (replace — during the window, this station's bumps
    come ONLY from bumps/{StationName}/holiday/):
      {
        "name": "Christmas Bumps Only",
        "pool_type": "bump",
        "mode": "annual",
        "start_month": 12, "start_day": 1,
        "end_month": 12, "end_day": 31,
        "bump_theme": "holiday",
        "behavior": "replace"
      }
    """
    require_master()
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Body must be JSON object.")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Body must be JSON object.")
    try:
        rule = PoolCalendarIO().create_rule(body)
    except PoolCalendarValidationError as e:
        raise HTTPException(status_code=400, detail=str(e))
    _log.info("Created pool calendar rule %s (%s)", rule.get("id"), rule.get("name"))
    return rule


@router.put("/rules/{rule_id}", dependencies=[Depends(require_admin)])
async def update_rule(rule_id: int, request: Request):
    """Update an existing rule. All fields optional; supplied fields
    replace existing values. To toggle enabled on/off use the PATCH
    endpoint (slightly cheaper)."""
    require_master()
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Body must be JSON object.")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Body must be JSON object.")
    io = PoolCalendarIO()
    try:
        updated = io.update_rule(rule_id, body)
    except PoolCalendarValidationError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if updated is None:
        raise HTTPException(status_code=404, detail=f"No pool calendar rule with id {rule_id}")
    return updated


@router.patch("/rules/{rule_id}/enabled", dependencies=[Depends(require_admin)])
async def toggle_enabled(rule_id: int, request: Request):
    """Quick-toggle enabled state. Body: {\"enabled\": true|false}."""
    require_master()
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Body must be JSON object.")
    if not isinstance(body, dict) or "enabled" not in body:
        raise HTTPException(status_code=400, detail="Body must be {\"enabled\": bool}")
    io = PoolCalendarIO()
    try:
        updated = io.update_rule(rule_id, {"enabled": bool(body["enabled"])})
    except PoolCalendarValidationError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if updated is None:
        raise HTTPException(status_code=404, detail=f"No pool calendar rule with id {rule_id}")
    return updated


@router.delete("/rules/{rule_id}", dependencies=[Depends(require_admin)])
def delete_rule(rule_id: int):
    require_master()
    if not PoolCalendarIO().delete_rule(rule_id):
        raise HTTPException(status_code=404, detail=f"No pool calendar rule with id {rule_id}")
    _log.info("Deleted pool calendar rule %s", rule_id)
    return {"ok": True, "deleted": rule_id}
