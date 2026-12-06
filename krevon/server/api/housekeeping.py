"""HTTP API for cross-cutting housekeeping operations.

Currently exposes only orphan-sequence sweep. Future housekeeping
endpoints (catalog_entries dead-row sweep, expired-session purge,
etc.) belong here.

Endpoints
---------
  POST /housekeeping/sweep_orphan_sequences
       body: {"dry_run": bool}        (default true)
             optionally: {"station": "<network_name>"}

Returns the same dict shape the underlying sweep function emits —
see `krevon.sequence_housekeeping.sweep_orphan_sequences`.

All write paths are gated by the `require_master` role guard so
player-side requests are rejected. Spec: backlog/orphan_sequence_cleanup.md.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Request
from krevon.auth import require_admin

from krevon.server.api.role_guard import require_master
from krevon.sequence_housekeeping import sweep_orphan_sequences
from krevon import housekeeping_io, housekeeping_registry, housekeeping_agent
from krevon import transcode_quarantine as _tx_quarantine


router = APIRouter(prefix="/housekeeping", tags=["housekeeping"])
_log = logging.getLogger("Krevon.housekeeping_api")


@router.post("/sweep_orphan_sequences", dependencies=[Depends(require_admin)])
async def sweep_orphan_sequences_endpoint(request: Request):
    """Find (and optionally delete) orphan `named_sequence` rows.

    Body (all optional):
        dry_run (bool, default True): when False, actually delete.
        station (str, default None): limit to one network_name.

    Synchronous — the sweep is fast even on prod (single SELECT
    per station, a single DELETE per orphan). Returns the full
    report inline; no background-task / status-poll dance needed.
    """
    require_master()
    try:
        body = await request.json()
    except Exception:
        body = {}
    dry_run = bool(body.get("dry_run", True))
    station = body.get("station") or None
    result = sweep_orphan_sequences(dry_run=dry_run, station_filter=station)
    if not dry_run and result["total_deleted"] > 0:
        _log.info(
            "orphan_sequence sweep committed: %d rows across %d stations",
            result["total_deleted"],
            sum(1 for s in result["stations"].values() if s["deleted"] > 0),
        )
    return result


@router.get("/tasks")
def list_housekeeping_tasks():
    """Inspect the in-app scheduled-tasks framework.

    Returns the task table + agent state + which task_names have a
    handler registered. Open-read on master (no auth gate) — same
    discipline as /library/rebuild/status. The actual mutating
    endpoints (run-now, toggle enabled, edit schedule) require
    require_master and ship in a follow-up.

    Shape:
      {
        "agent": {
          "running": bool,
          "last_tick_at": iso,
          "last_fire_at": iso|null,
          "lifetime_fire_count": int,
          "interval_seconds": int,
          "last_error": str|null,
        },
        "registered_handlers": [task_name, ...],
        "tasks": [
          {
            "task_name": str,
            "enabled": bool,
            "schedule_kind": "daily_at"|"interval_seconds",
            "schedule_value": str,
            "last_run_at": iso|null,
            "last_run_status": "ok"|"error"|"skipped"|null,
            "last_run_log": str|null,
            "last_run_duration_ms": int|null,
            "next_run_at": iso|null,
            "created_at": iso,
            "handler_registered": bool,   # true iff task_name in registry
          },
          ...
        ]
      }
    """
    try:
        tasks = housekeeping_io.list_tasks()
    except Exception as e:
        _log.exception("list_tasks failed: %s", e)
        tasks = []
    registered = housekeeping_registry.all_registered()
    registered_set = set(registered)
    for t in tasks:
        t["enabled"] = bool(t.get("enabled"))
        t["handler_registered"] = t.get("task_name") in registered_set

    agent = housekeeping_agent.get_singleton()
    agent_status = agent.status() if agent else {"running": False}

    return {
        "agent": agent_status,
        "registered_handlers": registered,
        "tasks": tasks,
    }


# ---------------------------------------------------------------------------
# Transcode quarantine — read + delete the originals that the swap-in
# workflow set aside. Auto-sweeps daily at 03:15 with 30-day retention
# via the transcode_quarantine_sweep housekeeping task.
# ---------------------------------------------------------------------------


@router.get("/transcode_quarantine")
async def transcode_quarantine_scan():
    """List quarantined originals (read-only). UI's "Preview" path."""
    require_master()
    return _tx_quarantine.scan()


@router.post("/transcode_quarantine/delete", dependencies=[Depends(require_admin)])
async def transcode_quarantine_delete(request: Request):
    """Delete one or more quarantined files (or everything older than N days).

    Body (exactly one of these must be present):
      names: [str, ...]        — quarantine-relative paths (e.g. ``2026-05-14/foo.avi``)
      older_than_days: int     — bulk-delete everything older than N days
      delete_all: bool         — equivalent to older_than_days=0

    Optional:
      dry_run: bool (default false)

    Path validation rejects anything that doesn't resolve cleanly under
    the quarantine root — defense in depth even though the endpoint is
    capability-gated to master operators.
    """
    require_master()
    try:
        body = await request.json()
    except Exception:
        body = {}
    names = body.get("names")
    older = body.get("older_than_days")
    delete_all = bool(body.get("delete_all"))
    dry_run = bool(body.get("dry_run", False))

    if delete_all:
        older = 0
        names = None
    if names is not None and older is not None:
        raise ValueError("specify only ONE of names / older_than_days / delete_all")
    if names is None and older is None:
        raise ValueError("must specify names, older_than_days, or delete_all=true")

    if names is not None:
        result = _tx_quarantine.delete(names=list(names), dry_run=dry_run)
    else:
        result = _tx_quarantine.delete(older_than_days=int(older), dry_run=dry_run)

    if not dry_run and result["deleted_count"] > 0:
        _log.info(
            "transcode_quarantine: deleted %d file(s) totaling %d bytes",
            result["deleted_count"], result["deleted_bytes"],
        )
    return result
