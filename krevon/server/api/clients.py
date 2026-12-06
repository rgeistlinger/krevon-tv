"""HTTP API for the clients (player fleet) admin page.

Endpoints
---------
GET    /system/clients                  cached snapshot (every known player)
POST   /system/clients/refresh          force immediate poll
GET    /system/clients/targets          read persistent target list
PUT    /system/clients/targets          replace persistent target list
POST   /system/clients/sync/{ip}        push DB+config sync to one player

Internal Python modules still use the historical "fleet_*" names
(fleet_monitor, fleet_targets, runtime/fleet_targets.json) — those
are implementation detail. The public surface is "clients".
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request

from krevon import fleet_monitor, fleet_targets
from krevon.auth import require_capability
from krevon.server.api.role_guard import require_master

router = APIRouter(prefix="/system/clients", tags=["clients"])
_CL = Depends(require_capability("system.clients"))
_log = logging.getLogger("Krevon.clients_api")


@router.get("")
def get_fleet():
    """Latest cached snapshot. Stale-tolerant — entries that
    haven't been successfully polled in the staleness window are
    flipped to health=down by the monitor.

    Also includes `connected_clients` — players observed making
    inbound requests to this master via the presence middleware
    (see krevon/player_presence.py). This is how players behind NAT
    that connect through the public CF tunnel show up on the Clients
    page without anyone having to add them to fleet_targets manually.
    Inbound clients carry only what they tell us (IP, optional
    hostname, user-agent, last path, last seen) — no health roll-up,
    no playback status; full health needs the outbound monitor's
    poll path.
    """
    from krevon import player_presence, player_command_queue
    inbound = player_presence.snapshot()
    # Attach per-host command history so the UI can render
    # "✓ Sync done 30s ago" right on the card without a second
    # network roundtrip.
    for c in inbound:
        host = c.get("hostname") or (f"ip:{c['ip']}" if c.get("ip") else None)
        if host:
            c["recent_commands"] = player_command_queue.history_for_host(host, limit=3)

    monitor = fleet_monitor.get_singleton()
    if monitor is None:
        return {
            "players": [],
            "connected_clients": inbound,
            "last_poll_at": None,
            "poll_interval_seconds": None,
            "note": "Fleet monitor not running on this box (master/standalone only).",
        }
    snap = monitor.snapshot()
    # The curated grid only shows operator-curated players from
    # runtime/fleet_targets.json. The fleet monitor blends those with
    # passive-registry IPs (boxes that synced once but were never
    # added to the curated list), which used to leak into the grid as
    # ghost "DOWN" cards (e.g. roaming office laptops with churning
    # public IPs). Passive/inbound clients now surface only in the
    # `connected_clients` section below the grid.
    curated_ips = {t["ip"] for t in fleet_targets.load() if t.get("ip")}
    snap["players"] = [p for p in snap.get("players", []) if p.get("ip") in curated_ips]
    snap["connected_clients"] = inbound
    return snap


@router.post("/{target_host}/cmd", dependencies=[_CL])
async def enqueue_player_command(target_host: str, request: Request):
    """Operator → player command enqueue. Body shape:
      { "command": "sync_from_master", "params": {...optional...} }

    Master writes a queue record. The target player picks it up on
    its next /player/cmd/poll and reports back via
    /player/cmd/<id>/result. Returns the new command id so the UI
    can track this specific in-flight command.

    `target_host` is the player's stable hostname (the value it
    sends as X-Krevon-Player-Host on its other master requests).
    Mirrors the legacy /system/clients/sync/{ip} push endpoint but
    works for players behind NAT — see
    krevon/player_command_queue.py for the architectural rationale.
    """
    require_master()
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Body must be JSON.")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Body must be a JSON object.")
    command = body.get("command")
    if not command or not isinstance(command, str):
        raise HTTPException(status_code=400, detail="`command` is required.")
    params = body.get("params") or {}
    if not isinstance(params, dict):
        raise HTTPException(status_code=400, detail="`params` must be an object.")
    from krevon import player_command_queue
    try:
        record = player_command_queue.enqueue(
            target_host=target_host,
            command=command,
            params=params,
            actor="portal",
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return record


@router.get("/cmd/{cmd_id}")
def get_player_command(cmd_id: str):
    """Operator UI poll — fetch a single command's state. Used to
    render "in flight / done / error" feedback on a button the
    operator just clicked, until the result lands."""
    from krevon import player_command_queue
    rec = player_command_queue.get(cmd_id)
    if rec is None:
        raise HTTPException(
            status_code=404,
            detail=(
                f"Command {cmd_id} not found — may have completed and "
                f"been pruned, or the master process restarted."
            ),
        )
    return rec


@router.post("/refresh", dependencies=[_CL])
def refresh_fleet():
    """Trigger an immediate poll instead of waiting for the next
    cycle. Useful after the operator just added a target."""
    require_master()
    monitor = fleet_monitor.get_singleton()
    if monitor is None:
        raise HTTPException(
            status_code=503,
            detail="Fleet monitor not running on this box.",
        )
    monitor.force_poll()
    return monitor.snapshot()


@router.get("/targets")
def get_targets():
    """Persistent target list (operator-curated)."""
    return {"targets": fleet_targets.load()}


@router.post("/sync/{ip}", dependencies=[_CL])
def sync_player(ip: str, port: int = 0):
    """Tell a single player to resync its DB from master right now.
    Proxies to the player's /system/sync-from-master endpoint
    server-side so the browser doesn't hit CORS.

    `ip` is required (path param). `port` is optional — if omitted we
    scan the usual Krevon player port range (same logic as the
    post-restore fleet-wide ping). Returns the player's own response
    so the UI can surface sync result detail.

    NOTE: synchronous def (NOT async). FastAPI runs sync handlers in
    a threadpool so the long-blocking requests.post() doesn't pin
    the event loop — important here because the player turns around
    and calls master back (GET /system/db/dump) during its sync; if
    we held the event loop the callback would time out.
    """
    require_master()
    import requests as _requests

    if port:
        candidate_ports = (int(port),)
    else:
        candidate_ports = fleet_monitor.CANDIDATE_PORTS  # range(7979, 4251) was EMPTY

    last_err = None
    for p in candidate_ports:
        url = f"http://{ip}:{p}/system/sync-from-master"
        try:
            # Long read-timeout: the player downloads the full DB +
            # every station config from master, which on a big library
            # can comfortably take 30-60s. Connect-timeout stays
            # short so an unreachable IP doesn't block the request.
            resp = _requests.post(url, timeout=(5, 120))
            if resp.status_code == 200:
                body = {}
                try: body = resp.json()
                except Exception: pass
                # Kick the fleet monitor so the NEXT /system/clients
                # snapshot sees the fresh last_synced / drift — without
                # this the card keeps showing the pre-sync timestamp
                # until the monitor's own poll cycle comes around.
                try:
                    monitor = fleet_monitor.get_singleton()
                    if monitor is not None:
                        monitor.force_poll()
                except Exception:
                    pass
                return {"ok": True, "ip": ip, "port": p, "result": body}
            last_err = f"HTTP {resp.status_code} on port {p}"
            # 4xx/5xx means we reached the right port; don't keep trying.
            raise HTTPException(status_code=502, detail=last_err)
        except HTTPException:
            raise
        except _requests.RequestException as e:
            last_err = f"port {p}: {e.__class__.__name__}"
            continue

    raise HTTPException(
        status_code=502,
        detail=f"No Krevon player responded on {ip} (tried ports {candidate_ports[0]}-{candidate_ports[-1]}). Last error: {last_err}",
    )


@router.put("/targets", dependencies=[_CL])
async def put_targets(request: Request):
    """Replace the persistent target list. Validates each entry and
    returns 400 on malformed input. After save, kicks off an
    immediate poll so the page reflects the new targets without a
    15-second wait."""
    require_master()
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Body must be JSON object.")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Body must be JSON object.")
    raw_targets = body.get("targets")
    if not isinstance(raw_targets, list):
        raise HTTPException(status_code=400, detail="'targets' must be an array.")
    try:
        saved = fleet_targets.save(raw_targets)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        _log.exception("fleet_targets save failed: %s", e)
        raise HTTPException(status_code=500, detail="Save failed. See server logs for details.")
    # Kick a refresh so the snapshot includes the new targets right
    # away instead of waiting for the next scheduled tick.
    monitor = fleet_monitor.get_singleton()
    if monitor is not None:
        monitor.force_poll()
    return {"targets": saved}
