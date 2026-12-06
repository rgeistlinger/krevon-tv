"""HTTP API for the Game Rentals system (M-GR-2).

Endpoints
---------

  Reads (open — used by both TV browse page and admin portal)
    GET    /games/rentals                      list active rentals
    GET    /games/rentals/by-system/{system}   active rentals for one system
    GET    /games/rentals/available-slots/{system}
                                               {total, used, available}
    GET    /games/rentals/all                  active + returned (capped)

  Lifecycle (master-only — players forward through portal proxy if
  they want to call from the TV-side page)
    POST   /games/rent                         {library_entry_id} → rental + slot
    POST   /games/{rental_id}/return           check-in
    DELETE /games/rentals/{rental_id}          admin force-return alias

The rent path mutates the slot's confs/<file>.json AFTER the DB row
is committed. The return path mutates back to idle. StationManager
is reloaded in-process so /stations reflects the new state
immediately; players pick up the new config via /system/sync-from-
master.

Save-state wipe lives in M-GR-4 — for v1 the return path doesn't
touch save_state_path even when set; the wipe is filed as the next
milestone.
"""

from __future__ import annotations

import logging
import os
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request

from krevon.auth import require_admin, require_user_or_player
from fastapi.responses import JSONResponse, Response

from krevon import game_rentals_io, game_rentals_pool
from krevon.library_io import LibraryIO
from krevon.server.api._master_proxy import proxy_get_to_master_if_player
from krevon.station_manager import StationManager
from krevon.ppv_credit_io import GameCreditIO, InsufficientCredits, MasterUnreachable

router = APIRouter(prefix="/games/rentals", tags=["game_rentals"])
_log = logging.getLogger("Krevon.game_rentals_api")


# ---------------------------------------------------------------------
# Player → master forwarding. Same idea as PPV's _forward_post but at
# the FastAPI handler layer instead of the DAL layer, because rentals
# require coordinated DB write + station-config mutation + manager
# reload — all of which MUST happen on master, not the player. Forward
# the whole request once, return master's response verbatim.
# ---------------------------------------------------------------------

def _is_player_with_master() -> "tuple[bool, str | None]":
    """Returns (is_player, master_url_or_None)."""
    try:
        conf = StationManager().server_conf
    except Exception:
        return (False, None)
    if conf.get("role") != "player":
        return (False, None)
    url = conf.get("master_url")
    return (True, url.rstrip("/") if isinstance(url, str) else None)


def _forward_to_master(method: str, path: str, *,
                       body: "dict | None" = None,
                       qs: str = "") -> Response:
    """POST/DELETE forwarder — used when this box is a player and the
    write needs to land on master. Returns a Response so the caller
    can simply `return _forward_to_master(...)`."""
    is_player, master_url = _is_player_with_master()
    if not is_player:
        raise RuntimeError("_forward_to_master called from non-player role")
    if not master_url:
        raise HTTPException(
            status_code=503,
            detail="This player has no master_url configured; cannot forward rental write.",
        )
    import requests as _requests
    target = f"{master_url}{path}"
    if qs:
        target = f"{target}?{qs}"
    try:
        # The master's admin force-return requires a user or a player:
        # authenticate as this player with the master's media secret.
        from krevon.server.api.watch_progress import _media_headers
        hdrs = _media_headers()
        if method == "POST":
            r = _requests.post(target, json=(body or {}), headers=hdrs,
                               timeout=15)
        elif method == "DELETE":
            r = _requests.delete(target, headers=hdrs, timeout=15)
        else:
            raise ValueError(f"Unsupported forwarder method: {method}")
    except _requests.RequestException as e:
        raise HTTPException(
            status_code=504,
            detail=f"Server at {master_url} unreachable: {e}",
        )
    ct = r.headers.get("Content-Type", "application/octet-stream")
    if ct.startswith("application/json"):
        try:
            return JSONResponse(content=r.json(), status_code=r.status_code)
        except ValueError:
            pass
    return Response(content=r.content, status_code=r.status_code, media_type=ct)


def _pool_config():
    """Load + validate the games_rentals block from the schema-
    validated server_conf, so the always-on default (channel 4 + NES
    401-405 + SNES 406-410) takes effect even when main_config.json
    has no explicit games_rentals key. Returns None only on
    pathological config shapes (load_pool_config rejects bad data).
    """
    sm = StationManager()
    return game_rentals_pool.load_pool_config(sm.server_conf)


def _require_pool():
    cfg = _pool_config()
    if cfg is None:
        # Should be effectively unreachable post-2026-05-01 (the
        # schema default coerces null/bad shapes to the populated
        # defaults). Kept for defense-in-depth: a future hand-edit
        # of server_conf at runtime could in theory wipe the block.
        raise HTTPException(
            status_code=503,
            detail="Game rentals temporarily unavailable. "
                   "Try again in a moment.",
        )
    return cfg


# ---------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------

@router.get("")
async def list_active_rentals(request: Request):
    """Every currently-active rental across all systems. Used by the
    admin portal and (via select) by the TV browse page when it
    needs to show 'X / Y NES slots in use' on the system picker.

    Players proxy to master — the rentals table is master-authoritative
    (and not part of the synced DB on every player), so a local read
    on a Linux player 500s with "no such table".
    """
    proxied = await proxy_get_to_master_if_player(request)
    if proxied is not None:
        return proxied
    rentals = game_rentals_io.GameRentalsIO().list_active()
    return {"rentals": rentals}


@router.get("/by-system/{system}")
def list_active_rentals_by_system(system: str):
    rentals = game_rentals_io.GameRentalsIO().list_active_by_system(system)
    return {"system": system.lower(), "rentals": rentals}


@router.get("/available-slots/{system}")
def available_slots(system: str):
    """How many slots are configured + how many are currently free
    for this system. Drives the "all slots in use" badge on the
    TV browse page."""
    cfg = _require_pool()
    pool = game_rentals_pool.slot_channels_for_system(cfg, system)
    if not pool:
        raise HTTPException(
            status_code=404,
            detail=f"system {system!r} has no slots configured. "
                   f"Configured systems: {cfg.get('systems') or []}",
        )
    used = game_rentals_io.GameRentalsIO().active_slot_channels_for_system(system)
    return {
        "system": system.lower(),
        "total": len(pool),
        "used": len(used),
        "available": max(0, len(pool) - len(used)),
        "pool_channels": pool,
        "used_channels": used,
    }


@router.get("/all")
def list_all_rentals(limit: int = 200):
    """History view — active + returned. Used by admin portal."""
    rentals = game_rentals_io.GameRentalsIO().list_all(limit=limit)
    return {"rentals": rentals}


# ---------------------------------------------------------------------
# Lifecycle — master-only writes
# ---------------------------------------------------------------------

# /games/rent and /games/{rental_id}/return are NOT under the
# /games/rentals prefix because the kickoff API design used
# /games/rent for the action verb. Those endpoints are registered
# on a separate router below.


@router.delete("/{rental_id}", dependencies=[Depends(require_user_or_player)])
def admin_force_return(rental_id: int):
    """Admin override: force-return an active rental even if the user
    didn't initiate it. Same lifecycle as a normal return — flips
    the row to 'returned' + reverts the slot station to idle.

    Player → master forwarding: the slot mutation must run on master,
    so a player calling this just forwards the DELETE to master.
    """
    is_player, _ = _is_player_with_master()
    if is_player:
        return _forward_to_master("DELETE", f"/games/rentals/{rental_id}")
    return _do_return(rental_id)


# ---------------------------------------------------------------------
# Action verbs (separate prefix-less router to match the kickoff
# spec: POST /games/rent, POST /games/{rental_id}/return)
# ---------------------------------------------------------------------

action_router = APIRouter(prefix="/games", tags=["game_rentals"])


@action_router.post("/rent")
async def rent_game(request: Request):
    """Body: {"library_entry_id": <int>}.

    Atomically claim the next free slot for the entry's system,
    insert an active rental row, and patch the slot's station
    config so the rented game is playable on its assigned channel.
    Returns the rental + the slot_channel so the caller (TV browse
    page) can issue the local /player/channels/{slot} tune.

    Player → master forwarding: the slot mutation must run on master,
    so a player just forwards the POST. Master executes locally.
    """
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Body must be JSON.")
    is_player, _ = _is_player_with_master()
    if is_player:
        return _forward_to_master("POST", "/games/rent", body=body)
    # Renting spends a credit: a paired TV or someone allowed to rent
    # (release review 2026-12-04).
    from krevon.server.api.ppv import require_household_renter
    require_household_renter(request, "premium.games.rent")
    cfg = _require_pool()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Body must be a JSON object.")
    entry_id = body.get("library_entry_id")
    try:
        entry_id = int(entry_id)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="library_entry_id (int) required.")

    entry = LibraryIO().get_entry_by_id(entry_id)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"library_entry {entry_id} not found.")
    if (entry.get("category") or "") != "games":
        raise HTTPException(
            status_code=400,
            detail=f"library_entry {entry_id} is not a game (category={entry.get('category')!r}).",
        )
    system = (entry.get("system") or "").strip().lower()
    if not system:
        raise HTTPException(status_code=400, detail=f"library_entry {entry_id} has no system.")
    pool = game_rentals_pool.slot_channels_for_system(cfg, system)
    if not pool:
        raise HTTPException(
            status_code=400,
            detail=f"system {system!r} has no slots configured. "
                   f"Configured systems: {cfg.get('systems') or []}",
        )

    # Dedupe: if this exact game is already actively rented (its
    # slot is still claimed), don't double-rent. Return the existing
    # rental so the caller can tune to the existing channel instead
    # of creating a phantom second slot. No credit charge — same
    # rental, same week, already paid.
    dedupe_dal = game_rentals_io.GameRentalsIO()
    existing = dedupe_dal.active_rental_for_entry(entry_id)
    if existing:
        return {
            "rental": existing,
            "slot_channel": existing.get("slot_channel"),
            "already_rented": True,
            "credited": False,
        }

    # M-GR-6 — credit gate. Same household weekly allowance PPV
    # uses, same try_purchase / finalize_watch lifecycle. Game key
    # is the ROM basename (e.g. "Contra (U).nes"); already-rented-
    # this-week is free under PPV's rules so re-renting the same
    # game later in the week doesn't double-charge.
    rom_basename = os.path.basename(entry.get("realpath") or "")
    credit_key = rom_basename or f"game_entry_{entry_id}"
    credit_result: dict = {"credited": False, "reason": "skipped"}
    try:
        credit_result = GameCreditIO().try_purchase(credit_key)
    except InsufficientCredits as e:
        raise HTTPException(status_code=402, detail=str(e))
    except MasterUnreachable as e:
        raise HTTPException(
            status_code=503,
            detail=(
                "Cannot reach the credit ledger. "
                "Check your network connection and try again. "
                f"({e})"
            ),
        )
    except Exception as e:
        # Don't block playback on an unexpected credit-system bug —
        # mirrors PPV's policy. Slot count remains the hard cap.
        _log.warning("Game rental credit gate error for %s: %s", credit_key, e)

    # Claim the slot in a single atomic block (DB row + station file).
    dal = game_rentals_io.GameRentalsIO()
    try:
        rental = dal.claim_slot(
            library_entry_id=entry_id,
            system=system,
            pool_slots_for_system=pool,
        )
    except game_rentals_io.SlotPoolExhausted as e:
        # Refund the credit we just charged — slot exhaustion is a
        # SERVER-side fail, not a user choice. Best-effort.
        try:
            GameCreditIO().finalize_watch(credit_key, watched_seconds=0)
        except Exception:
            pass
        raise HTTPException(status_code=409, detail=str(e))

    slot_ch = rental["slot_channel"]
    try:
        game_rentals_pool.claim_slot_station(slot_ch, entry)
    except Exception as e:
        # Mutation failed — roll back the DB row + refund the credit
        # so we don't leave a phantom rental pointing at an idle slot
        # OR a charged credit for a rental that didn't actually land.
        _log.exception("Slot mutation failed; rolling back rental %d: %s",
                       rental.get("id"), e)
        try:
            dal.return_rental(rental["id"])
        except Exception:
            pass
        try:
            GameCreditIO().finalize_watch(credit_key, watched_seconds=0)
        except Exception:
            pass
        raise HTTPException(
            status_code=500,
            detail=f"Slot mutation failed: {e}. Rental rolled back.",
        )

    # In-process StationManager reload so this master's /stations and
    # guide reflect the new rental immediately.
    game_rentals_pool.reload_station_manager()

    # Auto-tune the requesting player to the slot channel. The TV
    # browse page is loaded from master (origin=master), so its
    # local /player/channels/{n} call would go to master not the
    # player. Master has to perform the tune itself by HTTPing back
    # to the player it can see in the fleet snapshot for the
    # requesting client IP. Best-effort — failure here doesn't
    # roll back the rental; admin can manual-tune.
    #
    # Runs in a thread executor so the synchronous `requests` calls
    # inside (player /system/sync-from-master with up-to-120s timeout
    # + the /player/channels/{n} tune) don't block the FastAPI event
    # loop. Without this, health checks, admin portal, and concurrent
    # rentals all stall for the duration of the player sync — seen
    # 2026-04-28 evening as the master going unresponsive for ~30s
    # after every rent. asyncio.to_thread keeps the loop free.
    import asyncio
    auto_tune = await asyncio.to_thread(
        _auto_tune_requesting_player, request, slot_ch,
    )

    return {
        "ok": True,
        "rental": rental,
        "slot_channel": slot_ch,
        "auto_tune": auto_tune,
        "credit": credit_result,
        "library_entry": {
            "id": entry.get("id"),
            "title": entry.get("title"),
            "system": entry.get("system"),
            "image_url": entry.get("image_url"),
        },
    }


def _auto_tune_requesting_player(request: Request, slot_channel: int) -> dict:
    """Look up the requesting client's IP in the fleet snapshot,
    find the player's URL (IP:port), and HTTP-issue the tune. Returns
    a {ok, player_url, error?} dict for the response so the TV page
    can show a fallback message if it didn't fire.

    Lives on master (this endpoint is master-only after forwarding).
    """
    try:
        client_ip = request.client.host if request.client else None
    except Exception:
        client_ip = None
    if not client_ip:
        return {"ok": False, "error": "no_client_ip"}

    # Look up the player in the fleet snapshot.
    try:
        from krevon import fleet_monitor
        monitor = fleet_monitor.get_singleton()
        snapshot = monitor.snapshot() if monitor else None
    except Exception as e:
        _log.warning("auto_tune: fleet snapshot failed: %s", e)
        return {"ok": False, "error": f"fleet_unavailable: {e}", "client_ip": client_ip}

    if not snapshot:
        return {"ok": False, "error": "no_fleet", "client_ip": client_ip}

    players = snapshot.get("players") or []
    match = next((p for p in players if p.get("ip") == client_ip and p.get("port")), None)
    if not match:
        return {
            "ok": False,
            "error": "client_not_in_fleet",
            "client_ip": client_ip,
            "hint": ("Add this player to the persistent client list at "
                     "/static/clients.html so master can route auto-tune."),
        }

    player_url = f"http://{match['ip']}:{match['port']}"
    import requests as _requests

    # 1) Force the player to sync its station configs from master
    #    BEFORE tuning. Without this the player tunes to the slot
    #    channel using its CACHED idle-state config (sentinel rom
    #    dir, hidden=true) and libretro launches with no ROM.
    #    Long timeout because /system/sync-from-master pulls the
    #    full DB + every station config — can be 30-60s on a big
    #    library.
    sync_url = f"{player_url}/system/sync-from-master"
    try:
        sr = _requests.post(sync_url, timeout=(5, 120))
        if not sr.ok:
            return {"ok": False,
                    "error": f"player_sync_http_{sr.status_code}",
                    "player_url": player_url}
    except _requests.RequestException as e:
        return {"ok": False, "error": f"player_sync_failed: {e}",
                "player_url": player_url}

    # 2) Now tune. Short timeout — player writes to its channel
    #    socket and returns ~immediately.
    tune_url = f"{player_url}/player/channels/{int(slot_channel)}"
    try:
        r = _requests.get(tune_url, timeout=5)
        if not r.ok:
            return {"ok": False, "error": f"player_returned_http_{r.status_code}",
                    "player_url": player_url}
        return {"ok": True, "player_url": player_url}
    except _requests.RequestException as e:
        return {"ok": False, "error": f"player_unreachable: {e}",
                "player_url": player_url}


@action_router.post("/{rental_id}/return")
def return_game_endpoint(rental_id: int):
    """User-initiated check-in. Same code path as admin force-return.
    Player → master forwarding mirrors the rent path."""
    is_player, _ = _is_player_with_master()
    if is_player:
        return _forward_to_master("POST", f"/games/{rental_id}/return")
    return _do_return(rental_id)


def _do_return(rental_id: int) -> dict:
    """Shared check-in path used by both POST /games/{rental_id}/return
    and DELETE /games/rentals/{rental_id}."""
    cfg = _require_pool()
    dal = game_rentals_io.GameRentalsIO()
    rental = dal.get(rental_id)
    if rental is None:
        raise HTTPException(status_code=404, detail=f"rental {rental_id} not found.")
    if rental.get("state") != "active":
        # Idempotent — re-returning a returned rental is a no-op.
        return {"ok": True, "rental": rental, "noop": True}

    slot_ch = rental.get("slot_channel")

    # Mutate file FIRST, then flip row. If file mutation fails the
    # rental stays active and admin can retry — prevents the inverse
    # phantom (DB returned but file still claimed).
    try:
        game_rentals_pool.release_slot_station(slot_ch, _load_main_config())
    except Exception as e:
        _log.exception("Slot release-mutation failed for rental %d: %s",
                       rental_id, e)
        raise HTTPException(
            status_code=500,
            detail=f"Slot mutation failed: {e}. Rental stays active.",
        )

    updated = dal.return_rental(rental_id)
    game_rentals_pool.reload_station_manager()

    # M-GR-4: clean console for the next renter. SHA1 the ROM,
    # DELETE the matching save state on every healthy player.
    # Best-effort — if a player misses the wipe (offline, different
    # save-state key format, etc.), the only consequence is the
    # next renter inherits the previous run's state for THAT box.
    wipe_summary = _wipe_save_state_for_rental(rental)
    if wipe_summary:
        # Standalone test masters / fresh-install masters have no
        # registered players, so every check-in returns
        # `errors: ['no_fleet']` with attempted=0. That's expected
        # not actionable, so demote to debug. Log at info when we
        # actually tried to wipe somewhere.
        attempted = wipe_summary.get("attempted") or 0
        only_no_fleet = (
            attempted == 0
            and wipe_summary.get("errors") == ["no_fleet"]
        )
        if only_no_fleet:
            _log.debug("save state wipe for rental %d: %s (no players in fleet — skipped)",
                       rental_id, wipe_summary)
        else:
            _log.info("save state wipe for rental %d: %s", rental_id, wipe_summary)

    # M-GR-6: refund-within-grace. PPV's finalize_watch refunds the
    # credit when watched_seconds < refund_grace_seconds (default
    # 600s = 10 min). So returning a rental within 10 min of
    # claiming it == "I changed my mind, refund me." After that
    # window the credit is consumed.
    refund_summary = _maybe_refund_rental(rental)
    if refund_summary:
        _log.info("credit refund for rental %d: %s", rental_id, refund_summary)

    return {
        "ok": True,
        "rental": updated,
        "save_state_wipe": wipe_summary,
        "credit_refund": refund_summary,
    }


def _maybe_refund_rental(rental: dict) -> dict:
    """Try to refund the credit charged at rent time. PPV's
    finalize_watch decides whether to refund based on the
    refund_grace_seconds window — we just call it with
    watched_seconds=0 and return the result."""
    try:
        entry = LibraryIO().get_entry_by_id(int(rental.get("library_entry_id") or 0))
    except Exception as e:
        return {"skipped": f"library lookup failed: {e}"}
    if entry is None:
        return {"skipped": "library entry not found"}
    rom_basename = os.path.basename(entry.get("realpath") or "")
    credit_key = rom_basename or f"game_entry_{rental.get('library_entry_id')}"
    try:
        result = GameCreditIO().finalize_watch(credit_key, watched_seconds=0)
        return result if isinstance(result, dict) else {"ok": True, "result": str(result)}
    except Exception as e:
        return {"skipped": f"finalize_watch failed: {e}"}


def _wipe_save_state_for_rental(rental: dict) -> dict:
    """Comprehensive rental cleanup: tells every fleet player to wipe
    save state + fetched ROM cache (HTTP mode) + extracted ZIP cache
    for the returned ROM. Sends the rental's library path; player
    derives all SHAs/keys from it.

    Replaces the previous SHA1-only DELETE which only wiped save state
    AND was buggy for ZIP'd ROMs (master computed SHA of the .zip;
    player keys save state by SHA of the EXTRACTED inner ROM — they
    never matched).

    Returns a summary {library_path, attempted, ok, errors} for
    logging. Never raises.
    """
    library_entry_id = rental.get("library_entry_id")
    if not library_entry_id:
        return {"skipped": "no library_entry_id"}
    try:
        entry = LibraryIO().get_entry_by_id(int(library_entry_id))
    except Exception as e:
        return {"skipped": f"library lookup failed: {e}"}
    if entry is None:
        return {"skipped": f"library_entry {library_entry_id} not found"}

    # Library path is what the player needs — derive from realpath if
    # only that's set (older entries) or from the canonical path field.
    library_path = entry.get("path") or ""
    if not library_path:
        realpath = entry.get("realpath") or ""
        from krevon.media_path import to_library_path
        library_path = to_library_path(realpath) if realpath else ""
    if not library_path:
        return {"skipped": "no library_path on entry"}

    # Find every reachable player and fan out the DELETE.
    players: list = []
    try:
        from krevon import fleet_monitor
        monitor = fleet_monitor.get_singleton()
        snapshot = monitor.snapshot() if monitor else None
        if snapshot:
            players = [
                p for p in (snapshot.get("players") or [])
                if p.get("ip") and p.get("port")
            ]
    except Exception as e:
        _log.warning("rental cleanup: fleet snapshot failed: %s", e)

    if not players:
        return {"library_path": library_path, "attempted": 0, "ok": 0, "errors": ["no_fleet"]}

    import requests as _requests
    import urllib.parse as _urlparse
    ok = 0
    total_wiped_per_player: list = []
    errors: list = []
    qs = _urlparse.urlencode({"library_path": library_path})
    for p in players:
        url = f"http://{p['ip']}:{p['port']}/player/emulator/rental-artifacts?{qs}"
        try:
            r = _requests.delete(url, timeout=8)
            if r.status_code == 200:
                ok += 1
                try:
                    body = r.json()
                    total_wiped_per_player.append({
                        "player": p['ip'],
                        "wiped": body.get("total_wiped", 0),
                    })
                except Exception:
                    pass
            elif r.status_code == 404:
                # Linux player or older Mac build — endpoint doesn't
                # exist. Not a failure, just skipped.
                ok += 1
            else:
                errors.append(f"{p['ip']}: HTTP {r.status_code}")
        except _requests.RequestException as e:
            errors.append(f"{p['ip']}: {e.__class__.__name__}")

    return {
        "library_path": library_path,
        "attempted": len(players),
        "ok": ok,
        "per_player": total_wiped_per_player,
        "errors": errors,
    }


def _load_main_config():
    """Helper for _do_return — returns the schema-validated
    server_conf, NOT raw main_config.json. As of 2026-05-01
    games_rentals has a non-null schema default (always-on rentals),
    and the consumers of this helper need that default applied so
    fresh installs route through the same pool logic as configured
    ones.
    """
    sm = StationManager()
    return sm.server_conf or {}


# =====================================================================
# Game Credits — separate ledger from PPV. Mirrors /ppv/credits/* with
# the same shape so the portal UI can use the same client logic with
# a different prefix. PIN-protected via the same PPV PIN (design
# decision 2026-04-25 — same household, same admin, no need to
# memorize two PINs).
# =====================================================================

from pydantic import BaseModel as _CreditsBaseModel


class _GameBonusRequest(_CreditsBaseModel):
    amount: int
    note: Optional[str] = None
    pin: str


class _GameTryPurchaseRequest(_CreditsBaseModel):
    filename: str


class _GameFinalizeWatchRequest(_CreditsBaseModel):
    filename: str
    watched_seconds: float
    # When the play ended (player clock) — a queued finalize is judged
    # at its end, not when it finally reaches the master.
    ended_at: Optional[str] = None
    purchase_id: Optional[int] = None


class _GameCreditsSettingsRequest(_CreditsBaseModel):
    enabled: bool


credits_router = APIRouter(prefix="/games/credits", tags=["game_credits"])


@credits_router.get("/status")
async def game_credits_status():
    from krevon.secrets_store import has_ppv_pin
    status = GameCreditIO().week_status()
    status["pin_configured"] = has_ppv_pin()
    return status


@credits_router.get("/history")
async def game_credits_history(limit: int = 100):
    return {"entries": GameCreditIO().history(limit=max(1, min(500, limit)))}


@credits_router.get("/rented")
async def game_credits_rented():
    """Set of game ROM keys purchased (and not refunded) this week.
    Mirrors /ppv/credits/rented for symmetry."""
    io = GameCreditIO()
    return {
        "filenames": sorted(io.rented_filenames_this_week()),
        "purchases": io.refundable_purchases(),
    }


@credits_router.post("/try-purchase")
def game_credits_try_purchase(body: _GameTryPurchaseRequest, request: Request):
    """Player → master forwarding: charge a game credit. Returns 402
    if out of credits. Only for a paired TV or someone allowed to rent,
    and only for a game of this library (404 otherwise, nothing charged)."""
    from krevon.server.api.ppv import require_household_renter
    require_household_renter(request, "premium.games.rent")
    io = GameCreditIO()
    # A player box hands the purchase to the master, which checks the
    # name against its own library.
    if io._master_url() is None and not io.library_has(body.filename):
        raise HTTPException(status_code=404, detail="Not a game from this library")
    try:
        return io.try_purchase(body.filename)
    except InsufficientCredits as e:
        raise HTTPException(status_code=402, detail=str(e))


@credits_router.post("/finalize-watch")
def game_credits_finalize_watch(body: _GameFinalizeWatchRequest, request: Request):
    """Player → master forwarding: record watch duration; auto-refund
    if user bailed within the grace window."""
    from krevon.server.api.ppv import require_household_renter
    require_household_renter(request, "premium.games.rent")
    return GameCreditIO().finalize_watch(body.filename, body.watched_seconds,
                                         ended_at=body.ended_at,
                                         purchase_id=body.purchase_id)


@credits_router.post("/bonus")
async def game_credits_bonus(body: _GameBonusRequest, request: Request):
    """Grant bonus game credits for the current week. PIN required —
    same PIN as PPV credits (design decision 2026-04-25)."""
    from krevon.server.api.role_guard import require_master
    require_master()
    from krevon.secrets_store import has_ppv_pin, verify_ppv_pin
    # PIN-rate-limit reuse — import the PPV helpers so PPV + Game
    # bonus attempts share the same per-IP backoff (so a PIN
    # brute-force can't switch endpoints to dodge).
    from krevon.server.api.ppv import _client_ip, _check_pin_rate_limit, _record_pin_failure

    if not has_ppv_pin():
        raise HTTPException(status_code=400, detail="PIN is not configured. Set a PIN first.")
    ip = _client_ip(request)
    _check_pin_rate_limit(ip)
    if not verify_ppv_pin(body.pin):
        _record_pin_failure(ip)
        # 403, not 401: a 401 makes the portal sign its user out.
        raise HTTPException(status_code=403, detail="Incorrect PIN")
    if not isinstance(body.amount, int) or body.amount == 0:
        raise HTTPException(status_code=400, detail="amount must be a non-zero integer")
    if abs(body.amount) > 99:
        raise HTTPException(status_code=400, detail="amount must be between -99 and 99")
    try:
        status = GameCreditIO().grant_bonus(body.amount, note=body.note)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "status": status}


@credits_router.post("/settings", dependencies=[Depends(require_admin)])
async def game_credits_settings(body: _GameCreditsSettingsRequest):
    """Admin toggle for the game credit ledger. When False the
    try_purchase / finalize_watch paths short-circuit (no debit)."""
    from krevon.server.api.role_guard import require_master
    require_master()
    import json, os
    cfg_path = "confs/main_config.json"
    # Process-wide locked atomic write via StationIO.update_main_config.
    # A second review 2026-05-13 caught this writer as an
    # untracked clobber-pattern site.
    try:
        from krevon.station_io import StationIO
        StationIO().update_main_config(
            lambda cfg: cfg.__setitem__("game_credits_enabled", bool(body.enabled))
        )
    except Exception:
        raise HTTPException(status_code=500, detail="Save failed.")
    try:
        from krevon.station_manager import StationManager
        sm = StationManager()
        if hasattr(sm, "load_main_config"):
            sm.load_main_config()
    except Exception:
        pass
    return {"ok": True, "enabled": bool(body.enabled)}
