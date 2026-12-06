"""REST endpoints for the database backup / restore subsystem.

All backup operations route through ``krevon.backup_manager``; this
module is a thin HTTP adapter with input validation, auth (the
restore confirmation code), and error-to-HTTP mapping.

Endpoints
---------
GET    /system/backups              list all backups
POST   /system/backups              create a new backup
DELETE /system/backups/{filename}   delete one backup
POST   /system/backups/{filename}/pin      set pinned flag
POST   /system/backups/{filename}/restore  queue restore + signal exit
GET    /system/backups/config       read current retention settings
"""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Depends, HTTPException, Request

from krevon import backup_manager
from krevon.auth import require_capability
from krevon.station_manager import StationManager

router = APIRouter(prefix="/system/backups", tags=["backups"])
_BK = Depends(require_capability("system.backups"))
_log = logging.getLogger("Krevon.backups_api")


def _retention_count() -> int:
    """Read retention_count from main_config.json, fall back to default.

    Allows the user to override the default 20 via a new optional
    ``backup_retention_count`` key without a code change.
    """
    try:
        server_conf = StationManager().server_conf
        raw = server_conf.get("backup_retention_count")
        if raw is not None:
            return max(0, int(raw))
    except Exception:
        pass
    return backup_manager.DEFAULT_RETENTION_COUNT


# -----------------------------------------------------------------------
# Listing
# -----------------------------------------------------------------------


@router.get("")
def list_backups():
    entries = backup_manager.list_backups()
    return {
        "backups": [e.to_dict() for e in entries],
        "retention_count": _retention_count(),
    }


@router.get("/config")
def backup_config():
    """Lightweight endpoint for the UI to read just the retention
    setting without having to parse the full backup list."""
    return {"retention_count": _retention_count()}


# -----------------------------------------------------------------------
# Create
# -----------------------------------------------------------------------


@router.post("", dependencies=[_BK])
async def create_backup(request: Request):
    from krevon.server.api.role_guard import require_master
    require_master()
    try:
        body = await request.json()
    except Exception:
        body = {}
    label = body.get("label") if isinstance(body, dict) else None
    pinned = bool(body.get("pinned", False)) if isinstance(body, dict) else False

    try:
        entry = backup_manager.create_backup(
            label=label,
            pinned=pinned,
            is_auto=False,
            retention_count=_retention_count(),
        )
    except FileNotFoundError as e:
        # No live DB yet - catalog hasn't been built.
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        _log.exception("Backup creation failed: %s", e)
        raise HTTPException(status_code=500, detail="Backup failed. See server logs for details.")

    return {"status": "ok", "backup": entry.to_dict()}


# -----------------------------------------------------------------------
# Delete
# -----------------------------------------------------------------------


@router.delete("/{filename}", dependencies=[_BK])
def delete_backup(filename: str):
    from krevon.server.api.role_guard import require_master
    require_master()
    try:
        backup_manager.delete_backup(filename)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {"status": "ok", "deleted": filename}


# -----------------------------------------------------------------------
# Pin / unpin
# -----------------------------------------------------------------------


@router.post("/{filename}/pin", dependencies=[_BK])
async def set_pinned(filename: str, request: Request):
    from krevon.server.api.role_guard import require_master
    require_master()
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body.")
    if not isinstance(body, dict) or "pinned" not in body:
        raise HTTPException(
            status_code=400,
            detail="Body must be {'pinned': true|false}.",
        )
    pinned = bool(body["pinned"])

    try:
        entry = backup_manager.set_pinned(filename, pinned)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {"status": "ok", "backup": entry.to_dict()}


# -----------------------------------------------------------------------
# Restore
# -----------------------------------------------------------------------


@router.post("/{filename}/restore")
async def restore_backup(filename: str, request: Request, user=_BK):
    """Queue a restore and signal the player to exit.

    Body: {"password": "<the signed-in user's own password>"}

    A restore throws away everything since the backup, so the person
    doing it re-enters their password (it used to be a shared 4-digit
    "restart code", removed 2026-11-28 with the remote-restart feature).
    On success, writes the pending-restore marker and sends the
    player an exit command. The actual file swap happens on the next
    player startup (via ``backup_manager.apply_pending_restore`` in
    krevon_player.py), which is the only safe time to touch the DB.
    """
    from krevon.server.api.role_guard import require_master
    require_master()
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body.")
    password = body.get("password") if isinstance(body, dict) else None
    if not isinstance(password, str) or not password:
        raise HTTPException(
            status_code=400,
            detail="Enter your password to confirm the restore.",
        )
    # Same limiter as the sign-in page: this is a password check.
    from krevon import auth as kauth
    from krevon.server.api.auth import _LOGIN_LIMIT, _client_ip
    ip = _client_ip(request)
    _LOGIN_LIMIT.check(ip)
    if kauth.verify_password(getattr(user, "username", ""), password) is None:
        _LOGIN_LIMIT.record(ip, ok=False)
        raise HTTPException(status_code=403, detail="Wrong password.")
    _LOGIN_LIMIT.record(ip, ok=True)

    # Two restore paths depending on deployment shape:
    #
    # - Headless master (no local MPV): apply the restore IN-PROCESS
    #   right now via apply_inline_restore. The marker-and-exit pattern
    #   doesn't work here because there's no player to "exit and restart
    #   to pick up the marker" — the FastAPI server itself owns the DB.
    #   This was a real bug pre-fix: clicking restore on a headless
    #   master wrote a marker that nothing ever consumed.
    #
    # - Standalone (single box, MPV running): keep the marker-and-exit
    #   flow. The player has open DB handles via StationPlayer; the
    #   only safe time to swap the file is when the player process is
    #   between lifetimes. Standalone is unchanged from prior behavior.
    from krevon.server.api.role_guard import is_headless_master

    if is_headless_master():
        # The restore and the players' resyncs block (SQLite copy, HTTP
        # calls), and a resyncing TV calls straight back here for the
        # database: both run in worker threads so the server keeps
        # answering meanwhile.
        try:
            result = await asyncio.to_thread(
                backup_manager.apply_inline_restore, filename)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except FileNotFoundError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except Exception as e:
            _log.exception("Inline restore failed: %s", e)
            raise HTTPException(status_code=500, detail="Inline restore failed. See server logs for details.")

        # After the master's DB is rolled back, every player still has
        # the OLD synced copy. Ping known players to trigger an
        # immediate resync; otherwise they'd serve stale-but-locally-
        # cached data until the next hourly cron. Best-effort —
        # individual ping failures don't fail the restore call.
        ping_results = await asyncio.to_thread(_ping_known_players_to_resync)
        result["players_pinged"] = ping_results

        # Make the response shape consistent with the standalone path
        # so frontend code doesn't have to branch on "mode".
        result["status"] = "restored"
        result["filename"] = filename
        return result

    # Standalone path (unchanged).
    try:
        backup_manager.queue_restore(filename)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))

    # Signal the player to exit so the next supervisor respawn picks
    # up the pending-restore marker. If the player is not running
    # (no command queue), we still return success - the marker is on
    # disk and will apply at the next manual start.
    signalled = False
    try:
        queue = request.app.state.player_command_queue
        if queue is not None:
            queue.put({"command": "exit"})
            signalled = True
    except Exception as e:
        _log.warning("Could not signal player exit: %s", e)

    return {
        "status": "queued",
        "filename": filename,
        "player_signalled": signalled,
        "mode": "marker",
        "note": (
            "Restore will be applied at the next player startup. "
            "If the player is managed by systemd it will come back up "
            "automatically. Otherwise, restart krevon_player.py manually."
        ),
    }


def _ping_known_players_to_resync():
    """Tell every recently-seen player to immediately resync from master.

    Walks the in-memory player_registry (populated as a side effect of
    /system/db/dump requests) and POSTs to each player's
    /system/sync-from-master endpoint. We try a small set of ports
    because individual player boxes can run on different ports
    (bedroom is 4243, others are 7979, etc).

    Returns a list of {ip, status, detail} dicts so the response can
    show the user what worked. Designed to never raise — restore
    success doesn't depend on any individual ping.
    """
    import requests
    from krevon import player_registry

    # Range of ports a player's API server might listen on. Covers:
    #   - 7979: master + standalone default
    #   - 4243: bedroom Linux player
    #   - 4246: KrevonPlayer.app (Mac native player) default
    #   - 4244, 4245, 4247-4250: room for future boxes without needing
    #     a code change every time we add one
    # Trying every port per IP is cheap — connection refused fails in
    # <1ms, so even an all-miss IP returns in well under a second.
    # Better fix later: have the player include its listening port in
    # a header on /system/db/dump so master records it explicitly
    # rather than scanning. For now the range covers every shape of
    # Krevon box we'd plausibly run on the household LAN.
    from krevon import fleet_monitor
    candidate_ports = fleet_monitor.CANDIDATE_PORTS  # range(7979, 4251) was EMPTY

    ips = player_registry.known_player_ips()
    if not ips:
        return []

    out = []
    for ip in ips:
        last_status = "unreachable"
        last_detail = "no Krevon player responded on any candidate port"
        for port in candidate_ports:
            url = f"http://{ip}:{port}/system/sync-from-master"
            try:
                resp = requests.post(url, timeout=5)
                if resp.status_code == 200:
                    last_status = "synced"
                    last_detail = f"port {port} OK"
                    break
                # 4xx/5xx but reached — record it and stop trying
                # other ports (we found the right one, it just failed).
                last_status = "error"
                last_detail = f"port {port} HTTP {resp.status_code}"
                break
            except requests.RequestException:
                # Try next port.
                continue
        out.append({"ip": ip, "status": last_status, "detail": last_detail})
        _log.info("Post-restore ping %s -> %s (%s)", ip, last_status, last_detail)
    return out
