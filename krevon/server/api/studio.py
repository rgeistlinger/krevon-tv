"""Studio channel API — couch-side station management (channel 99).

The on-TV Studio page (/static/studio_tv.html) is loaded by player
webviews with no admin session, so its actions can't use the portal's
cookie auth. Instead the whole channel sits behind a 4-digit Studio
PIN (adult-PIN pattern, 2026-09-25: behind the admin PIN):

* PIN setup — one-time, from the TV, when no studio_pin exists yet
* PIN unlock → short-lived in-memory token
* every other endpoint requires the token (X-Studio-Token header)

Actions reuse the SAME internals as the Lineup page — one scheduling
brain, two skins. Rebuilds go through the standard rules-rebuild
worker so progress polling (/programming/overrides/regen-status)
behaves identically. Destructive operations (delete rule/station)
are deliberately NOT exposed here: the couch adds and adjusts,
never demolishes.
"""
from __future__ import annotations

import logging
import secrets as _secrets
import threading
import time
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, Request

from krevon import commercials_mode as _commercials_mode
from krevon import secrets_store as _ss
from krevon.server.api._rate_limit import AttemptLimiter

router = APIRouter(prefix="/studio", tags=["studio"])
_log = logging.getLogger("Krevon.studio_api")

_TOKEN_TTL_SECONDS = 30 * 60
_tokens: Dict[str, float] = {}
_lock = threading.Lock()

_PIN_LIMIT = AttemptLimiter(
    max_failures=5,
    window_seconds=60,
    lockout_seconds=60,
    name="failed Studio PIN attempt",
)


# From the internet (through the tunnel) every caller shares one socket
# address, so the limit above is five tries a minute for all of them —
# 7,200 a day, a 4-digit PIN in under a day and a half, and a Studio
# token can delete rules and rebuild every station (review 2026-10-03).
# Tunnel callers also share this hourly budget. TVs on the LAN never
# touch it, so nobody outside can lock the couch out.
_TUNNEL_PIN_LIMIT = AttemptLimiter(
    max_failures=10,
    window_seconds=3600,
    lockout_seconds=3600,
    name="failed Studio PIN attempt",
)


def _client_ip(request: Request) -> str:
    return (request.client.host if request.client else "?") or "?"


def _issue_token() -> Dict[str, Any]:
    token = _secrets.token_urlsafe(32)
    expires = time.time() + _TOKEN_TTL_SECONDS
    with _lock:
        _tokens[token] = expires
    return {"token": token, "expires_at": expires}


def _require_token(request: Request) -> None:
    token = (request.headers.get("X-Studio-Token")
             or request.query_params.get("token") or "")
    with _lock:
        now = time.time()
        for t in [t for t, exp in _tokens.items() if exp <= now]:
            del _tokens[t]
        if token in _tokens:
            # Sliding refresh — an active couch session stays unlocked.
            _tokens[token] = now + _TOKEN_TTL_SECONDS
            return
    raise HTTPException(status_code=401, detail="Studio PIN unlock required")


async def _forward_if_player(request: Request):
    """On a PLAYER box (Linux players run this same server), every
    /studio call forwards to the master verbatim — the PIN, tokens,
    rules and rebuild worker all live in exactly one place. Mirrors
    the Mac player's StudioRoutes proxy. Returns None on master/
    standalone (caller handles locally)."""
    from krevon.server.api.role_guard import is_player
    if not is_player():
        return None
    import asyncio as _aio

    import requests as _rq
    from fastapi.responses import Response as _Resp
    from krevon.station_manager import StationManager
    base = (StationManager().server_conf.get("master_url") or "").rstrip("/")
    if not base:
        raise HTTPException(status_code=503,
                            detail="master_url not configured on this player")
    url = base + request.url.path
    if request.url.query:
        url += "?" + request.url.query
    body = await request.body()
    headers = {}
    tok = request.headers.get("X-Studio-Token")
    if tok:
        headers["X-Studio-Token"] = tok
    if body:
        headers["Content-Type"] = "application/json"

    def _do():
        # 90s: station creation (validate + conf write + full
        # StationManager reload) outlives a short timeout, and the
        # master finishes the work while the player reports failure.
        return _rq.request(request.method, url, data=body or None,
                           headers=headers, timeout=90)
    try:
        r = await _aio.to_thread(_do)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502,
                            detail=f"master unreachable: {e}")
    return _Resp(content=r.content, status_code=r.status_code,
                 media_type=r.headers.get("content-type",
                                          "application/json"))


@router.get("/status")
async def studio_status(request: Request) -> Any:
    """PIN configured yet? Drives the page's setup-vs-unlock screen."""
    fwd = await _forward_if_player(request)
    if fwd is not None:
        return fwd
    import os as _os
    try:
        ver = int(_os.path.getmtime(_os.path.join(
            _os.path.dirname(_os.path.dirname(__file__)),
            "static", "studio_tv.html")))
    except OSError:
        ver = 0
    return {"ok": True, "pin_set": _ss.get_studio_pin() is not None,
            "page_ver": ver}


@router.post("/setup-pin")
async def setup_pin(request: Request) -> Dict[str, Any]:
    """One-time PIN creation from the TV. 409 once a PIN exists —
    changing it afterwards is a portal job."""
    # A player relays this to the master WITH its pairing token, so it
    # must only relay its own Studio page — not any device that asks it.
    from krevon.server.api.role_guard import is_player
    if is_player():
        from krevon import request_trust
        if not request_trust.is_local_webview(request):
            raise HTTPException(status_code=403,
                                detail="Set the Studio PIN on the TV itself.")
    fwd = await _forward_if_player(request)
    if fwd is not None:
        return fwd
    if _ss.get_studio_pin() is not None:
        raise HTTPException(status_code=409, detail="Studio PIN already set")
    # The first PIN is the household's to choose: an admin, or the Studio
    # page on one of its own (paired) TVs — not whoever reaches this
    # endpoint first (release review 2026-11-28).
    from krevon import auth as kauth
    kauth.require_admin_or_household_tv(request)
    body = await request.json()
    pin = str(body.get("pin") or "")
    try:
        _ss.set_studio_pin(pin)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    _log.info("Studio PIN configured (from %s)", _client_ip(request))
    return {"ok": True, **_issue_token()}


@router.post("/unlock")
async def unlock(request: Request) -> Dict[str, Any]:
    fwd = await _forward_if_player(request)
    if fwd is not None:
        return fwd
    ip = _client_ip(request)
    _PIN_LIMIT.check(ip)
    from krevon.server.api._rate_limit import via_tunnel
    remote = via_tunnel(request)
    if remote:
        _TUNNEL_PIN_LIMIT.check("tunnel")
    body = await request.json()
    pin = str(body.get("pin") or "")
    stored = _ss.get_studio_pin()
    if stored is None:
        raise HTTPException(status_code=409, detail="No Studio PIN set yet")
    import hmac
    if not hmac.compare_digest(pin.encode(), str(stored).encode()):
        _PIN_LIMIT.record(ip, ok=False)
        if remote:
            _TUNNEL_PIN_LIMIT.record("tunnel", ok=False)
        raise HTTPException(status_code=401, detail="Wrong PIN")
    _PIN_LIMIT.record(ip, ok=True)
    return {"ok": True, **_issue_token()}


@router.get("/overview")
async def overview(request: Request) -> Any:
    """Every rule-capable station with its rule counts — the Studio
    home screen."""
    fwd = await _forward_if_player(request)
    if fwd is not None:
        return fwd
    _require_token(request)
    from krevon.programming_io import ProgrammingIO
    from krevon.station_manager import StationManager
    prog = ProgrammingIO()
    out = []
    for s in StationManager().stations:
        if (s.get("network_type") or "").lower() != "standard":
            continue
        name = s.get("network_name")
        rules = prog.list_rules(name)
        out.append({
            "station": name,
            "channel": s.get("channel_number"),
            "logo": s.get("channel_logo") or None,
            "rules": len(rules),
            "paused": sum(1 for r in rules if not r.get("enabled")),
        })
    out.sort(key=lambda x: (x["channel"] is None, x["channel"]))
    return {"ok": True, "stations": out}


@router.get("/station")
async def station_detail(request: Request, station: str) -> Any:
    """A station's rules with show titles + next-up — same shape the
    Lineup page uses (shared _rule_with_extras)."""
    fwd = await _forward_if_player(request)
    if fwd is not None:
        return fwd
    _require_token(request)
    from krevon.regen_progress import get as _rp_get
    from krevon.server.api.programming import list_programming_rules
    body = list_programming_rules(station)
    running = None
    try:
        running = _rp_get().find_running_for_station(station)
    except Exception:  # noqa: BLE001
        pass
    # The station's Commercials setting: a back-to-back station's shows
    # can start "around" their time (2026-12-07).
    mode = None
    try:
        from krevon import commercials_mode as _cm
        from krevon.station_manager import StationManager
        conf = StationManager().station_by_name(station)
        mode = _cm.mode_of(conf) if conf else None
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "station": station,
            "rules": body.get("rules", []),
            "preemptions": body.get("preemptions", []),
            "rebuild_task_running": running,
            "commercials": mode}


@router.post("/rule/toggle")
async def rule_toggle(request: Request) -> Dict[str, Any]:
    """Pause <-> resume (the cursor keeps its place either way)."""
    fwd = await _forward_if_player(request)
    if fwd is not None:
        return fwd
    _require_token(request)
    from krevon import programming_rules as pr
    from krevon.programming_io import ProgrammingIO
    from krevon.server.api.programming import _rule_with_extras
    body = await request.json()
    uuid = str(body.get("uuid") or "")
    prog = ProgrammingIO()
    rule = prog.get_rule(uuid)
    if rule is None:
        raise HTTPException(status_code=404, detail="No such rule")
    if not rule.get("enabled"):
        # RESUME can walk back into cells claimed while it slept —
        # same claim-stack gate as a save (409 + preemptions answers).
        from krevon.server.api.programming import (
            _apply_preemption_answers, _open_contests)
        contests = _open_contests(dict(rule, enabled=True), uuid)
        answers = {str(a.get("other_uuid")): bool(a.get("take"))
                   for a in (body.get("preemptions") or [])}
        unanswered = [c for c in contests
                      if c["other_uuid"] not in answers]
        if unanswered:
            raise HTTPException(status_code=409,
                                detail={"contested": unanswered})
        prog.update_rule(uuid, enabled=True)
        rule = prog.get_rule(uuid)
        _apply_preemption_answers(prog, rule, contests, answers)
    else:
        prog.update_rule(uuid, enabled=False)
        rule = prog.get_rule(uuid)
    pr.compile_rule(rule)
    return {"ok": True, "rule": _rule_with_extras(rule)}


@router.get("/rule/episodes")
async def rule_episodes(request: Request, uuid: str = "") -> Any:
    """A sequential rule's episode list + cursor for the couch's
    'Set next episode' picker."""
    fwd = await _forward_if_player(request)
    if fwd is not None:
        return fwd
    _require_token(request)
    from krevon.server.api.programming import rule_episodes as _eps
    import asyncio as _aio
    return await _aio.to_thread(_eps, uuid)


@router.post("/rule/set-cursor")
async def rule_set_cursor(request: Request) -> Dict[str, Any]:
    """Aim a rule's cursor at any episode — 'Fridays start at S4'."""
    fwd = await _forward_if_player(request)
    if fwd is not None:
        return fwd
    _require_token(request)
    body = await request.json()
    uuid = str(body.get("uuid") or "")
    if not uuid:
        raise HTTPException(status_code=400, detail="uuid required")
    from krevon.server.api.programming import set_rule_cursor
    return await set_rule_cursor(uuid, request)


@router.post("/rule/restart")
async def rule_restart(request: Request) -> Dict[str, Any]:
    """Start a sequential show over from episode 1 — the only cursor
    move Studio offers (matches the Lineup card contract)."""
    fwd = await _forward_if_player(request)
    if fwd is not None:
        return fwd
    _require_token(request)
    from krevon import programming_rules as pr
    from krevon.programming_io import ProgrammingIO
    from krevon.server.api.programming import _rule_with_extras
    body = await request.json()
    uuid = str(body.get("uuid") or "")
    prog = ProgrammingIO()
    rule = prog.get_rule(uuid)
    if rule is None:
        raise HTTPException(status_code=404, detail="No such rule")
    pr.restart_rule(rule)
    return {"ok": True, "rule": _rule_with_extras(prog.get_rule(uuid))}


@router.post("/rebuild")
async def rebuild(request: Request) -> Dict[str, Any]:
    """Kick the standard rules-rebuild worker for a station; the page
    polls /programming/overrides/regen-status?task_id= like Lineup."""
    fwd = await _forward_if_player(request)
    if fwd is not None:
        return fwd
    _require_token(request)
    from krevon.server.api.programming import rebuild_programming_rules
    body = await request.json()
    station = str(body.get("station") or "")
    if not station:
        raise HTTPException(status_code=400, detail="station required")
    return rebuild_programming_rules(station)


# ---- Scheduling parity (2026-09-25 night: "the whole list tonight") ----
# Thin token-gated wrappers around the SAME portal functions the Lineup
# page calls. Route-level require_admin on those endpoints doesn't apply
# when the function is called directly — the Studio token is the auth
# here, same pattern as /studio/rebuild above. Payload shapes are the
# portal's own, so the two skins can never drift.

@router.post("/rule/preview")
async def rule_preview(request: Request) -> Any:
    """Dry-run conflict check for a candidate rule — the TV shows
    these on the Add confirm sheet, so displacement notes appear
    BEFORE the user approves (2026-09-26: 'i have to say thats okay
    before it proceeds right?')."""
    fwd = await _forward_if_player(request)
    if fwd is not None:
        return fwd
    _require_token(request)
    from krevon.server.api.programming import preview_programming_rule
    return await preview_programming_rule(request)


@router.post("/rule/create")
async def rule_create(request: Request) -> Any:
    """Add a rule from the couch. Body = the portal's POST
    /programming/rules payload (station_name, source_type, source_ref,
    days, start_time, duration_minutes, order_mode, kind...)."""
    fwd = await _forward_if_player(request)
    if fwd is not None:
        return fwd
    _require_token(request)
    from krevon.server.api.programming import create_programming_rule
    return await create_programming_rule(request)


@router.post("/rule/update")
async def rule_update(request: Request) -> Any:
    """Patch a rule (days / start_time / ...). Body = portal PATCH
    payload plus the uuid. Never touches the episode cursor."""
    fwd = await _forward_if_player(request)
    if fwd is not None:
        return fwd
    _require_token(request)
    body = await request.json()   # starlette caches; portal re-reads it
    uuid = str(body.get("uuid") or "")
    if not uuid:
        raise HTTPException(status_code=400, detail="uuid required")
    from krevon.server.api.programming import update_programming_rule
    return await update_programming_rule(uuid, request)


@router.post("/rule/delete")
async def rule_delete(request: Request) -> Any:
    """Remove a rule + its compiled overrides + sequence. The couch
    confirms twice before this fires; already-generated blocks air
    until the next rebuild."""
    fwd = await _forward_if_player(request)
    if fwd is not None:
        return fwd
    _require_token(request)
    body = await request.json()
    uuid = str(body.get("uuid") or "")
    if not uuid:
        raise HTTPException(status_code=400, detail="uuid required")
    from krevon.server.api.programming import delete_programming_rule
    return await delete_programming_rule(uuid)


@router.post("/preview-schedule")
async def preview_schedule_start(request: Request) -> Any:
    """Kick the portal's dry-run week preview: the real generator runs
    against a DB snapshot in a subprocess — nothing live is written.
    Returns a task_id; the TV polls /studio/preview-schedule/status."""
    fwd = await _forward_if_player(request)
    if fwd is not None:
        return fwd
    _require_token(request)
    body = await request.json()
    station = str(body.get("station") or "")
    if not station:
        raise HTTPException(status_code=400, detail="station required")
    from krevon.server.api.programming import start_schedule_preview
    return start_schedule_preview(station, int(body.get("days") or 7))


@router.get("/preview-schedule/status")
async def preview_schedule_state(request: Request, task_id: str = "") -> Any:
    fwd = await _forward_if_player(request)
    if fwd is not None:
        return fwd
    _require_token(request)
    from krevon.server.api.programming import schedule_preview_status
    return schedule_preview_status(task_id)


@router.get("/why")
async def why(request: Request, station: str = "", at: str = "") -> Any:
    """'Why is this on?' — plain-English decision trail for the block
    airing at `at` (couch Tier-3, 2026-09-26)."""
    fwd = await _forward_if_player(request)
    if fwd is not None:
        return fwd
    _require_token(request)
    if not station or not at:
        raise HTTPException(status_code=400, detail="station and at required")
    from krevon.server.api.programming import block_why
    return block_why(station, at)


@router.post("/once")
async def once_create(request: Request) -> Any:
    """'Just this once' — a dated one-shot override for a single slot.
    It outranks the weekly schedule for that date only (generator
    specificity rung), then never fires again. Regen runs async;
    poll /studio/once/status?task_id=."""
    fwd = await _forward_if_player(request)
    if fwd is not None:
        return fwd
    _require_token(request)
    body = await request.json()
    date = str(body.get("date") or "")
    station = str(body.get("station") or "")
    if not station or len(date) != 10:
        raise HTTPException(status_code=400,
                            detail="station and date (YYYY-MM-DD) required")
    from krevon.server.api.programming import (_trigger_regen_async,
                                               _validate_and_translate)
    cleaned = _validate_and_translate({
        "station_name": station,
        "start_time": body.get("start_time"),
        "duration_minutes": body.get("duration_minutes"),
        "source_type": body.get("source_type"),
        "source_ref": body.get("source_ref"),
        "label": body.get("label") or None,
        "active_from": date,
        "active_to": date,
    })
    from krevon.programming_io import ProgrammingIO
    from krevon.server.api.programming import _build_warnings
    created = ProgrammingIO().create_override(**cleaned)
    task_id, _deduped = _trigger_regen_async(created, action="create")
    return {"ok": True, "override_id": created["id"], "task_id": task_id,
            "warnings": _build_warnings(created)}


@router.post("/once/delete")
async def once_delete(request: Request) -> Any:
    """Remove a one-time change (or any hand-made override) and heal
    the window it claimed."""
    fwd = await _forward_if_player(request)
    if fwd is not None:
        return fwd
    _require_token(request)
    body = await request.json()
    oid = int(body.get("id") or 0)
    from krevon.programming_io import ProgrammingIO
    from krevon.server.api.programming import _trigger_regen_async
    prog_io = ProgrammingIO()
    existing = prog_io.get_override(oid)
    if existing is None or existing.get("rule_uuid"):
        raise HTTPException(status_code=404,
                            detail="No such one-time change")
    prog_io.delete_override(oid)
    task_id, _d = _trigger_regen_async(existing, action="delete")
    return {"ok": True, "task_id": task_id}


@router.get("/once/status")
async def once_status(request: Request, task_id: str = "") -> Any:
    fwd = await _forward_if_player(request)
    if fwd is not None:
        return fwd
    _require_token(request)
    from krevon.server.api.programming import regen_status
    return regen_status(task_id)


@router.get("/station-conf")
async def station_conf_get(request: Request, station: str = "") -> Any:
    """The couch-editable slice of a station's config, plus the
    available channel logos."""
    fwd = await _forward_if_player(request)
    if fwd is not None:
        return fwd
    _require_token(request)
    import os as _os

    from krevon.server.api.channel_logos import LOGOS_DIR
    from krevon.station_io import StationIO
    ok, raw, err = StationIO().read_raw_station_config(station)
    if not ok or not raw:
        raise HTTPException(status_code=404, detail=f"No station {station!r}")
    sc = raw.get("station_conf") or raw
    logos = []
    try:
        logos = sorted(f for f in _os.listdir(LOGOS_DIR)
                       if not f.startswith("."))
    except OSError:
        pass
    return {"ok": True,
            "network_name": sc.get("network_name"),
            "channel_number": sc.get("channel_number"),
            "commercial_free": bool(sc.get("commercial_free")),
            "commercials": _commercials_mode.mode_of(sc),
            "channel_logo": sc.get("channel_logo"),
            "logos": logos}


@router.post("/station-conf")
async def station_conf_set(request: Request) -> Any:
    """Apply couch edits to a station config: rename (portal's full
    cascade), channel number, commercial breaks, logo. Whitelisted
    fields only — everything else needs the portal."""
    fwd = await _forward_if_player(request)
    if fwd is not None:
        return fwd
    _require_token(request)
    body = await request.json()
    station = str(body.get("station") or "")
    changes = body.get("set") or {}
    if not station or not isinstance(changes, dict) or not changes:
        raise HTTPException(status_code=400, detail="station and set required")
    from krevon.server.api.stations import StationConfigRequest, update_station
    from krevon.station_io import StationIO
    ok, raw, err = StationIO().read_raw_station_config(station)
    if not ok or not raw:
        raise HTTPException(status_code=404, detail=f"No station {station!r}")
    sc = dict(raw.get("station_conf") or raw)
    allowed = {"network_name", "channel_number", "commercial_free",
               "commercials", "channel_logo"}
    for k, v in changes.items():
        if k not in allowed:
            raise HTTPException(status_code=400,
                                detail=f"{k} is portal-only")
        if k == "channel_number":
            v = int(v)
        if k == "commercial_free":
            v = bool(v)
            # The older toggle: breaks on, or no commercials on the grid.
            if "commercials" not in changes:
                sc["commercials"] = (_commercials_mode.ON_GRID if v
                                     else _commercials_mode.CLASSIC)
        if k == "commercials" and v not in _commercials_mode.MODES:
            raise HTTPException(status_code=400, detail="commercials must be one of "
                                + ", ".join(_commercials_mode.MODES))
        if k == "channel_logo" and not v:
            v = None
        sc[k] = v
    import asyncio as _aio
    result = await _aio.to_thread(
        update_station, station, StationConfigRequest(station_conf=sc))
    return {"ok": True, "network_name": sc.get("network_name"),
            "result": getattr(result, "model_dump", lambda: {})() or {}}


@router.get("/auto-extend")
async def auto_extend_view(request: Request) -> Any:
    """Extender agent state + how far each station's schedule runs."""
    fwd = await _forward_if_player(request)
    if fwd is not None:
        return fwd
    _require_token(request)
    from krevon.db_util import connect_db
    from krevon.liquid_io import LiquidIO
    from krevon.server.api.auto_extend import get_status
    horizons = {}
    try:
        with connect_db(LiquidIO().db_path) as conn:
            cur = conn.cursor()
            cur.execute("SELECT station, MAX(end_time) FROM liquid_blocks "
                        "GROUP BY station")
            horizons = {r[0]: r[1] for r in cur.fetchall()}
            cur.close()
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "agent": get_status(), "runs_through": horizons}


_fleet_jobs: Dict[str, Dict[str, Any]] = {}


@router.post("/rebuild-all")
async def rebuild_all(request: Request) -> Any:
    """Rebuild every station that has rules, one after another (a
    parallel stampede would fight over the schedule DB). Returns a
    task_id; poll /studio/rebuild-all/status."""
    fwd = await _forward_if_player(request)
    if fwd is not None:
        return fwd
    _require_token(request)
    return start_fleet_rebuild()


def start_fleet_rebuild() -> Dict[str, Any]:
    """Rebuild every standard station, one after another, in the
    background — shared by the TV's Studio channel and the portal's
    Lineup page (2026-11-14: rebuild-all existed on the TV but not in
    the web portal). One run at a time: a second
    press from either place joins the running one."""
    import threading
    import uuid as _uuid
    for tid, j in _fleet_jobs.items():
        if j.get("state") == "running":
            return {"ok": True, "task_id": tid, "deduped": True}
    from krevon.station_manager import StationManager
    todo = []
    for s in StationManager().stations:
        if (s.get("network_type") or "").lower() != "standard":
            continue
        name = s.get("network_name")
        # Every standard station, by its whole horizon — not "its first
        # compiled row", whose own dates would decide the window (see
        # programming.rebuild_programming_rules).
        todo.append((name, {"station_name": name}))
    task_id = _uuid.uuid4().hex
    _fleet_jobs[task_id] = {"state": "running", "total": len(todo),
                            "done": 0, "current": None, "stations": []}
    def _worker():
        job = _fleet_jobs[task_id]
        from krevon.server.api.programming import _trigger_regen
        try:
            for name, first in todo:
                job["current"] = name
                try:
                    res = _trigger_regen(first) or {}
                    if res.get("error"):
                        job["stations"].append(
                            {"station": name, "ok": False,
                             "error": str(res["error"])[:200]})
                    else:
                        job["stations"].append({"station": name, "ok": True})
                except Exception as e:  # noqa: BLE001
                    job["stations"].append({"station": name, "ok": False,
                                            "error": repr(e)[:200]})
                job["done"] += 1
            job["state"] = "done"
        except Exception as e:  # noqa: BLE001
            job["state"] = "error"
            job["error"] = repr(e)[:300]
        finally:
            job["current"] = None
    threading.Thread(target=_worker, name=f"krevon-fleet-rebuild-{task_id[:8]}",
                     daemon=True).start()
    return {"ok": True, "task_id": task_id, "total": len(todo)}


@router.get("/rebuild-all/status")
async def rebuild_all_status(request: Request, task_id: str = "") -> Any:
    fwd = await _forward_if_player(request)
    if fwd is not None:
        return fwd
    _require_token(request)
    return fleet_rebuild_status(task_id)


def fleet_rebuild_status(task_id: str) -> Dict[str, Any]:
    job = _fleet_jobs.get(task_id)
    if job is None:
        raise HTTPException(status_code=404, detail="No such task")
    return job


@router.get("/find")
async def find_show(request: Request, q: str = "") -> Any:
    """Global show finder: where does something air, fleet-wide?"""
    fwd = await _forward_if_player(request)
    if fwd is not None:
        return fwd
    _require_token(request)
    ql = (q or "").strip().lower()
    if len(ql) < 2:
        return {"ok": True, "matches": []}
    from krevon.programming_io import ProgrammingIO
    from krevon.server.api.programming import _rule_display_name
    from krevon.station_manager import StationManager
    prog_io = ProgrammingIO()
    matches = []
    for s in StationManager().stations:
        if (s.get("network_type") or "").lower() != "standard":
            continue
        name = s.get("network_name")
        for r in prog_io.list_rules(name):
            hay = " ".join(str(x) for x in
                           (r.get("source_ref"), r.get("show_title"),
                            r.get("label")) if x).lower()
            if ql in hay:
                matches.append({
                    "station": name,
                    "channel": s.get("channel_number"),
                    "uuid": r.get("uuid"),
                    "name": _rule_display_name(r),
                    "days": r.get("days") or [],
                    "start_time": r.get("start_time"),
                    "kind": r.get("kind"),
                    "enabled": bool(r.get("enabled", True)),
                    "rerun_of": r.get("rerun_of"),
                })
    matches.sort(key=lambda m: (m["channel"] is None, m["channel"]))
    return {"ok": True, "matches": matches[:40]}


@router.get("/lineup")
async def lineup(request: Request, station: str = "", hours: int = 14) -> Any:
    """The actual generated schedule from now forward — the 'Tonight'
    screen. Trimmed to what a 10-foot list needs (the raw blocks carry
    plans/reels the TV doesn't want)."""
    fwd = await _forward_if_player(request)
    if fwd is not None:
        return fwd
    _require_token(request)
    import asyncio as _aio
    from krevon.server.api.programming import tonight_blocks
    return await _aio.to_thread(tonight_blocks, station, hours)


@router.get("/hours")
async def hours_get(request: Request, station: str = "") -> Any:
    """Current off-air ranges (event cells from the station conf),
    coalesced for the couch: a signoff cell and its offair tail on the
    same days read as ONE row with signoff=true."""
    fwd = await _forward_if_player(request)
    if fwd is not None:
        return fwd
    _require_token(request)
    import asyncio as _aio
    from krevon.server.api.programming import get_station_programming
    body = await _aio.to_thread(get_station_programming, station)

    def _mins(t):
        h, m = str(t).split(":")
        return int(h) * 60 + int(m)

    rows = [r for r in body.get("conf_rows", [])
            if r.get("event") in ("signoff", "offair")]
    rows.sort(key=lambda r: (",".join(r["days"]), _mins(r["start_time"])))
    merged = []
    for r in rows:
        last = merged[-1] if merged else None
        if (last and last["days"] == r["days"]
                and last["end_time"] == r["start_time"]):
            last["end_time"] = r["end_time"]
            last["signoff"] = last["signoff"] or r["event"] == "signoff"
        else:
            merged.append({"days": r["days"],
                           "start_time": r["start_time"],
                           "end_time": r["end_time"],
                           "signoff": r["event"] == "signoff"})
    # Implicit dark ranges (2026-09-26: a grid cell with no content is
    # off-air time, recorded so a user can easily see it): cells with
    # NOTHING at all — no conf content, no
    # authored sign-off, no enabled rule — shown as their own rows.
    # Display-only: scheduling into them never asks a question.
    from krevon.programming_io import ProgrammingIO
    from krevon.server.api.programming import (_VALID_DAYS, _rule_days_of,
                                               _rule_span_for_day)
    inc = int(body.get("increment_minutes") or 30)
    nslots = 1440 // inc
    covered = {d: [False] * nslots for d in _VALID_DAYS}
    for r in body.get("conf_rows", []):
        em = _mins(r.get("end_time") or "24:00") or 1440
        for d in r.get("days", []):
            for m in range(_mins(r["start_time"]), em, inc):
                if 0 <= m < 1440:
                    covered[d][m // inc] = True
    try:
        rules = await _aio.to_thread(ProgrammingIO().list_rules, station)
    except Exception:  # noqa: BLE001
        rules = []
    for ru in rules:
        if not ru.get("enabled", True):
            continue
        for d in _rule_days_of(ru):
            rs, re_ = _rule_span_for_day(ru, d)
            for m in range(rs, min(re_, 1440), inc):
                covered[d][m // inc] = True
    dark_map: dict = {}
    for d in _VALID_DAYS:
        i = 0
        while i < nslots:
            if covered[d][i]:
                i += 1
                continue
            j = i
            while j < nslots and not covered[d][j]:
                j += 1
            dark_map.setdefault((i * inc, j * inc), []).append(d)
            i = j
    def _hh(m):
        return f"{m // 60:02d}:{m % 60:02d}" if m < 1440 else "24:00"
    dark_rows = [{"days": ds, "start_time": _hh(sm), "end_time": _hh(em)}
                 for (sm, em), ds in sorted(dark_map.items())]
    return {"ok": True, "station": station,
            "increment_minutes": body.get("increment_minutes") or 30,
            "rows": merged, "dark_rows": dark_rows}


# ---- Tier 2: station creation (2026-09-25 night, "lets start on
# tier 2 - making stations"). The couch builds a station from the
# SAME standard template + create path the portal's Stations admin
# uses; name, channel and the commercials switch are the only couch
# decisions, everything else is the template's rules-era defaults
# (uses_library, empty weekly grids, runtime media). ----

@router.get("/new-station-info")
async def new_station_info(request: Request) -> Any:
    """Channel numbers already spoken for + a suggested free one,
    so the couch picker can never land on a conflict."""
    fwd = await _forward_if_player(request)
    if fwd is not None:
        return fwd
    _require_token(request)
    from krevon import system_reserved_channels
    from krevon.station_manager import StationManager
    taken = set()
    for s in StationManager().stations:
        try:
            taken.add(int(s.get("channel_number")))
        except (TypeError, ValueError):
            pass
    reserved = set(system_reserved_channels.reserved_channels().keys())
    # First free number counting up from 2 — lands in the natural gap
    # of the user band (e.g. 19 when 2-18 + 20 are taken), not past
    # system channels like Studio's 99. Arrows adjust from there.
    suggested = 2
    while suggested in taken or suggested in reserved:
        suggested += 1
    return {"ok": True, "taken": sorted(taken),
            "reserved": sorted(reserved), "suggested": suggested}


@router.post("/station/create")
async def station_create(request: Request) -> Any:
    """Create a standard station from the couch: template + name +
    channel + commercials switch. All portal validation applies
    (reserved channels, name/channel conflicts, adult guard)."""
    fwd = await _forward_if_player(request)
    if fwd is not None:
        return fwd
    _require_token(request)
    import asyncio as _aio
    body = await request.json()
    name = str(body.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="name required")
    try:
        channel = int(body.get("channel"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="channel must be a number")
    from krevon.server.api.stations import (StationConfigRequest,
                                            create_station,
                                            get_station_template)
    sc = get_station_template("standard")["station_conf"]
    sc["network_name"] = name
    sc["channel_number"] = channel
    mode = body.get("commercials")
    if mode not in _commercials_mode.MODES:
        mode = (_commercials_mode.ON_GRID if body.get("commercial_free")
                else _commercials_mode.CLASSIC)
    sc["commercials"] = mode
    _commercials_mode.normalize(sc)
    return await _aio.to_thread(
        create_station, StationConfigRequest(station_conf=sc))


@router.post("/hours/edit")
async def hours_edit(request: Request) -> Any:
    """Set or clear off-air hours. Body = the portal's /station-hours
    payload (station, action set|clear, days, start_time, end_time,
    signoff). Refuses with the blocker list when real programming sits
    in the range, exactly like the portal."""
    fwd = await _forward_if_player(request)
    if fwd is not None:
        return fwd
    _require_token(request)
    from krevon.server.api.programming import edit_station_hours
    return await edit_station_hours(request)
