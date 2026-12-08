from fastapi import APIRouter, Request, HTTPException
import asyncio
import json
import logging
import socket as _socket
import subprocess
import shutil
import sys
import re
import platform
import threading
import time
from typing import Any, Dict, Optional
from krevon.station_manager import StationManager
from krevon import listen_port, player_command_queue
# platform_compat is dependency-light (no Qt); safe to import server-side so
# the mpv-IPC + state-file paths match the player process on every OS.
from krevon.qt import platform_compat

router = APIRouter(prefix="/player", tags=["player"])

logger = logging.getLogger("Krevon.player_api")

# ----- Channel-entry digit buffer + prev-channel history -----------------
# TV-remote number-pad presses come in one digit at a time; we buffer
# until the user hits E (commit) OR 1.5s of silence elapses. History
# tracks the two most-recent tuned channels so the dash button can
# toggle ("Last" semantics on a real TV).
#
# State is module-level + lock-guarded because FastAPI handlers in
# this file are sync `def` functions running in uvicorn's worker
# thread pool — multiple requests can land in parallel.
_channel_state_lock = threading.Lock()
_digit_buffer: str = ""
_digit_buffer_timer = None  # type: ignore[assignment]
_DIGIT_FLUSH_TIMEOUT = 1.5
_last_tuned_channel = None    # type: ignore[assignment]
_previously_tuned_channel = None  # type: ignore[assignment]
# Up/down tunes don't know the resulting channel at route time —
# the QT side resolves it. Schedule a delayed status-readback to
# capture the post-tune channel so prev_channel still works after
# d-pad surfing.
_RELATIVE_TUNE_READBACK_DELAY = 0.4

# ----- Server-side double-tap detection ----------------------------------
# Two same-direction seeks of magnitude > 10s within DOUBLE_TAP_WINDOW
# get upgraded to a 30s jump (vs the base 15s single-tap). Hold-to-
# scrub ticks (typically ±10s at 200ms cadence) flow through unchanged
# thanks to the strict `> 10` guard.
# 0.8s window — generous enough for physical TV-remote button taps
# (BLE event + bridge / curl spawn latency stacks ~150-250ms each
# side, so finger-paced double-taps land 700-1100ms apart). Web-remote
# clicks are faster and easily fit. Bumped from 0.5s 2026-05-01 after
# diag on Mac showed U2 taps arriving 1.1s apart.
_DOUBLE_TAP_WINDOW = 0.8
_DOUBLE_TAP_TOTAL = 30
_last_seek_at = 0.0
_last_seek_direction = 0

# ----- Overlay state (transport / volume / CC toast) ---------------------
# Module-level state polled by the Qt player at ~4Hz so the in-app
# overlay widgets (transport scrubber, volume bar, CC toast) can
# render without their own backchannel. Each entry has its own
# expiry timestamp; readers treat past-expiry entries as hidden.
_OVERLAY_TRANSPORT_TTL = 3.0
_OVERLAY_VOLUME_TTL = 1.2
_OVERLAY_SUBTITLES_TTL = 1.2
_OVERLAY_SEEK_HINT_TTL = 0.6
# Digit overlay TTL = digit-buffer flush timeout + a beat. The
# overlay should stay visible until the user finishes typing OR
# the buffer auto-flushes; expiring earlier would surprise them
# mid-entry. A bit longer than the 1.5s flush so the overlay is
# still readable as the channel actually changes.
_OVERLAY_DIGITS_TTL = 2.0
# Channel-info banner shown on tune-in to a STANDARD station (and
# re-triggerable via the remote's Info button). Lives at top of
# screen, replaces the old corner-banner channel-name flash for
# standard stations only. 4s feels like a cable-TV banner without
# being intrusive. Quick fade in/out is owned by the QML side.
_OVERLAY_INFO_BANNER_TTL = 4.0

_overlay_lock = threading.Lock()
_overlay_state = {
    "transport": {"expires_at": 0.0, "seek_hint": 0, "seek_hint_expires": 0.0},
    "volume": {"expires_at": 0.0, "level": 0, "muted": False},
    "subtitles": {"expires_at": 0.0, "on": False, "track_label": None},
    "digits": {"expires_at": 0.0, "buffer": ""},
    # Channel-info banner — guide-style now-showing card. All fields
    # blank by default so an old client polling overlay/state before
    # any tune doesn't see ghost data. Populated on tune-in for
    # standard stations only.
    "info_banner": {
        "expires_at": 0.0,
        "channel_number": 0,
        "network_name": "",
        "show_title": "",
        "season_number": 0,
        "episode_number": 0,
        "episode_title": "",
        "description": "",
        "image_url": "",
        "is_new": False,
    },
    # "Up Next" autoplay countdown card (TV Shows). Raised the moment an
    # episode ends, before the next one auto-plays, so the viewer gets a
    # Netflix-style notice + a chance to cancel (Back → hub) or skip the
    # wait (OK → play now). seconds_remaining is computed from expires_at
    # on each poll so the card counts itself down with no client timer.
    "up_next": {
        "expires_at": 0.0,
        "total_seconds": 0,
        "show_title": "",
        "season_number": 0,
        "episode_number": 0,
        "episode_title": "",
        "still_url": "",
    },
    # "Skip Intro" pill (TV Shows, media_segments Phase 1b). Re-marked
    # with a short TTL on every overlay poll while playback position
    # sits inside the episode's detected intro, so it vanishes on its
    # own the moment the intro is over or a seek leaves it.
    "skip_intro": {
        "expires_at": 0.0,
        "end_s": 0.0,
        "kind": "intro",     # "intro" | "recap" — one pill slot
    },
    # Squeezed end credits on a LIVE channel (2026-10-06, per-station
    # squeeze_credits): the tuner shrinks the picture into the upper
    # left when the credits start and raises this for the rest of the
    # entry; the Up Next panel fills the space around the picture.
    # Separate from up_next so OK / Back keep their live-TV meaning.
    "squeeze": {
        "expires_at": 0.0,
        "show_title": "",
        "season_number": 0,
        "episode_number": 0,
        "episode_title": "",
        "still_url": "",
        "channel_logo": "",
        "network_name": "",
        "starts_at": "",
        "lineup": [],
        "channel_number": 0,
    },
    # "Coming up next" corner during a Station ID (2026-12-04): the tuner
    # raises it for the ID's airtime with the programme that follows.
    "coming_up": {
        "expires_at": 0.0,
        "show_title": "",
        "starts_at": "",
        # The newest request's generation (the tuner's "gen"): its on and
        # off posts travel on separate threads and can arrive out of order.
        "gen": 0,
    },
}


# ---- Cross-channel severe-weather interrupt banner -------------------
# The player polls master's lean /weather/active-alerts at most once
# per _WX_TTL (master itself 5-min-caches the snapshot, so this is
# doubly gentle). overlay/state is hit ~4x/s by the Qt OverlayBridge,
# so the refresh runs in a background thread and the route only ever
# returns the cached value. dismissed_id suppresses the banner for an
# alert the user acknowledged until a new/escalated alert (different
# id) supersedes it.
_WX_TTL = 60.0
# Auto-dismiss the severe-weather interrupt banner this many seconds
# after it first appears for a given alert id. The banner informs the
# viewer then gets out of the way on its own — so a TV with no remote
# (or the iOS remote, which can't dismiss it) never gets stuck with
# it. A genuinely new / escalated alert (different id) shows again for
# a fresh window. Applies on every player (each runs this local
# server). 2026-05-18.
_WX_AUTO_DISMISS_SECS = 20.0
_wx_lock = threading.Lock()
_wx_state = {"at": 0.0, "refreshing": False,
             "alert": None, "dismissed_id": "",
             # auto-timeout tracking: which alert id we started the
             # 20s on-screen window for, and when (time.monotonic()).
             "shown_id": "", "shown_at": 0.0}


def _wx_refresh_async():
    import requests as _rq
    try:
        from krevon.station_manager import StationManager
        master = (StationManager().server_conf.get("master_url") or "").strip()
    except Exception:
        master = ""
    alert = None
    if master:
        try:
            r = _rq.get(master.rstrip("/") + "/weather/active-alerts",
                        timeout=8)
            if r.ok:
                lst = (r.json() or {}).get("alerts") or []
                if lst:
                    alert = lst[0]  # master already severity-sorted
        except Exception as e:  # noqa: BLE001
            logger.debug("wx active-alerts fetch failed: %s", e)
    with _wx_lock:
        _wx_state["alert"] = alert
        _wx_state["at"] = time.monotonic()
        _wx_state["refreshing"] = False


def _wx_alerts_enabled() -> bool:
    """Per-box kill switch for the cross-channel severe-weather
    interrupt banner. Defaults to True so the fleet is unaffected;
    set ``"weather_alert_enabled": false`` in a box's
    confs/main_config.json to suppress the popup on that player only
    (e.g. a TV with no remote yet, so the user can't dismiss it).
    Reversible — flip the flag back / remove the key + restart."""
    try:
        from krevon.station_manager import StationManager
        return bool(
            StationManager().server_conf.get("weather_alert_enabled", True)
        )
    except Exception:
        return True


def _wx_kick_refresh_if_stale():
    if not _wx_alerts_enabled():
        return
    now = time.monotonic()
    with _wx_lock:
        if _wx_state["refreshing"]:
            return
        if now - _wx_state["at"] < _WX_TTL:
            return
        _wx_state["refreshing"] = True
    threading.Thread(target=_wx_refresh_async, daemon=True).start()


def _wx_overlay_payload():
    if not _wx_alerts_enabled():
        return {"visible": False}
    now = time.monotonic()
    with _wx_lock:
        a = _wx_state["alert"]
        dismissed = _wx_state["dismissed_id"]
        if not a:
            return {"visible": False}
        aid = a.get("id") or ""
        # Start (or restart, for a new/escalated id) the 20s on-screen
        # window the first time we see this alert id.
        if aid and aid != _wx_state["shown_id"]:
            _wx_state["shown_id"] = aid
            _wx_state["shown_at"] = now
        shown_at = _wx_state["shown_at"]
    auto_expired = bool(aid) and (now - shown_at) >= _WX_AUTO_DISMISS_SECS
    visible = bool(aid) and aid != dismissed and not auto_expired
    return {
        "visible": visible,
        "id": a.get("id") or "",
        "event": a.get("event") or "",
        "headline": a.get("headline") or "",
        "severity": a.get("severity") or "",
    }


@router.post("/weather-alert/dismiss")
def weather_alert_dismiss():
    """Acknowledge the current severe-weather banner. It stays hidden
    until a different alert id (new or escalated) supersedes it."""
    with _wx_lock:
        a = _wx_state["alert"]
        if a and a.get("id"):
            _wx_state["dismissed_id"] = a["id"]
    return {"ok": True}


def _record_seek_check_double_tap(seconds: int):
    """Mirror PlayerState.recordSeekAndCheckDoubleTap on the Mac
    player. Returns (extra_seconds, display_hint)."""
    global _last_seek_at, _last_seek_direction
    direction = 1 if seconds > 0 else (-1 if seconds < 0 else 0)
    if direction == 0 or abs(seconds) <= 10:
        return (0, seconds)
    now = time.monotonic()
    with _channel_state_lock:
        is_rapid = (now - _last_seek_at) <= _DOUBLE_TAP_WINDOW
        if is_rapid and direction == _last_seek_direction:
            # Upgrade and reset so a third rapid press starts fresh.
            _last_seek_at = 0.0
            _last_seek_direction = 0
            extra = (_DOUBLE_TAP_TOTAL - abs(seconds)) * direction
            return (extra, _DOUBLE_TAP_TOTAL * direction)
        _last_seek_at = now
        _last_seek_direction = direction
    return (0, seconds)


def _mark_transport_overlay(seek_hint: int = 0):
    """Bump the transport overlay's expiry. Called from /playback/seek
    and /playback/toggle so the Qt overlay knows to render the
    bottom scrubber for the next 3s."""
    now = time.monotonic()
    with _overlay_lock:
        _overlay_state["transport"]["expires_at"] = now + _OVERLAY_TRANSPORT_TTL
        if seek_hint != 0:
            _overlay_state["transport"]["seek_hint"] = seek_hint
            _overlay_state["transport"]["seek_hint_expires"] = now + _OVERLAY_SEEK_HINT_TTL


def _mark_volume_overlay(level: int, muted: bool):
    now = time.monotonic()
    with _overlay_lock:
        _overlay_state["volume"]["expires_at"] = now + _OVERLAY_VOLUME_TTL
        _overlay_state["volume"]["level"] = max(0, min(100, level))
        _overlay_state["volume"]["muted"] = muted


def _mark_subtitles_overlay(on: bool, track_label):
    now = time.monotonic()
    with _overlay_lock:
        _overlay_state["subtitles"]["expires_at"] = now + _OVERLAY_SUBTITLES_TTL
        _overlay_state["subtitles"]["on"] = on
        _overlay_state["subtitles"]["track_label"] = track_label


def _mark_digits_overlay(buffer: str):
    """Show the channel-entry digits in the top-right corner so
    the user gets the same on-screen feedback they'd get from an
    old-school TV remote ("12_" while typing). Bumped on every
    digit press; cleared by commit / hide-on-tune."""
    now = time.monotonic()
    with _overlay_lock:
        _overlay_state["digits"]["expires_at"] = now + _OVERLAY_DIGITS_TTL
        _overlay_state["digits"]["buffer"] = buffer


def _mark_info_banner_overlay(*, channel_number: int, network_name: str,
                              show_title: str = "", season_number: int = 0,
                              episode_number: int = 0, episode_title: str = "",
                              description: str = "", image_url: str = "",
                              is_new: bool = False):
    """Set the channel-info banner state with a 4s expiry. The QML
    overlay polls /player/overlay/state and renders the banner while
    expires_at hasn't passed.

    Called from the tuner on standard-station tune-in AND from the
    /player/info_banner endpoint when the user re-presses the Info
    remote button. Both paths funnel through here so the same
    fade-in / fade-out cadence applies.
    """
    now = time.monotonic()
    with _overlay_lock:
        b = _overlay_state["info_banner"]
        b["expires_at"] = now + _OVERLAY_INFO_BANNER_TTL
        b["channel_number"] = int(channel_number) if channel_number else 0
        b["network_name"] = network_name or ""
        b["show_title"] = show_title or ""
        b["season_number"] = int(season_number) if season_number else 0
        b["episode_number"] = int(episode_number) if episode_number else 0
        b["episode_title"] = episode_title or ""
        b["description"] = description or ""
        b["image_url"] = image_url or ""
        b["is_new"] = bool(is_new)


def _fetch_now_showing_for_station(network_name: str) -> Optional[dict]:
    """Pull this station's current-block metadata from master's
    /system/now-showing endpoint. Returns None if master is
    unreachable, the network isn't in the response, or anything else
    goes wrong — caller falls back to the small corner banner.

    Best-effort with a short timeout: blocking the tune handler for
    longer than ~1s would make channel changes feel sluggish.
    """
    try:
        from krevon.station_manager import StationManager
        conf = StationManager().server_conf or {}
    except Exception:
        return None
    master_url = (conf.get("master_url") or "").strip().rstrip("/")
    # On the master itself, server_conf.master_url is empty; hit
    # localhost since the now-showing endpoint lives on us.
    if not master_url:
        port = listen_port.port(conf)
        master_url = f"http://127.0.0.1:{port}"
    try:
        import requests
        r = requests.get(f"{master_url}/system/now-showing", timeout=1.5)
        if not r.ok:
            return None
        body = r.json() or {}
    except Exception:
        return None
    for entry in (body.get("now") or []):
        if (entry.get("network_name") or "").strip() == network_name.strip():
            return entry
    return None


def _hide_digits_overlay():
    """Clear the digits overlay immediately. Called after commit /
    auto-flush so the user sees the buffer disappear at the same
    moment the channel actually changes."""
    with _overlay_lock:
        _overlay_state["digits"]["expires_at"] = 0.0
        _overlay_state["digits"]["buffer"] = ""


def _mark_up_next_overlay(*, seconds: float, show_title: str,
                          season_number: int, episode_number: int,
                          episode_title: str, still_url: str) -> None:
    """Raise the 'Up Next' autoplay countdown card for `seconds`. The
    overlay/state poll derives the live seconds-remaining from the
    expiry, so the card counts itself down with no client-side timer.
    Called (via the /library/entries/{uuid}/up-next-card route) by the
    tuner the instant a TV Shows episode ends, before it auto-plays the
    next one."""
    now = time.monotonic()
    with _overlay_lock:
        u = _overlay_state["up_next"]
        u["expires_at"] = now + max(1.0, float(seconds))
        u["total_seconds"] = int(round(float(seconds)))
        u["show_title"] = show_title or ""
        u["season_number"] = int(season_number or 0)
        u["episode_number"] = int(episode_number or 0)
        u["episode_title"] = episode_title or ""
        u["still_url"] = still_url or ""


def _hide_up_next_overlay() -> None:
    """Clear the Up Next card immediately so it never lingers over the
    next episode or the hub. Called by the tuner the moment it leaves
    the countdown (cancel / OK / elapsed)."""
    with _overlay_lock:
        _overlay_state["up_next"]["expires_at"] = 0.0


def _up_next_active() -> bool:
    """True while the Up Next countdown card is on screen — used to
    decide whether an OK press should skip the countdown (play now)
    rather than forward to the hidden webview."""
    with _overlay_lock:
        return time.monotonic() < _overlay_state["up_next"]["expires_at"]


# ---- Media segments (intro / credits) playback context ---------------
# Set by web_playback._resolve_and_queue_episode the moment a TV Shows
# episode is queued: the file mpv will play, its detected intro/credits
# windows (media_segments, synced from the master), and the PRE-RESOLVED
# next-episode card payload (static for the whole playback — no mid-play
# lookups). The overlay/state poll (~4Hz) drives everything from mpv's
# live position: the Skip Intro pill inside the intro window, and the
# credits-timed Up Next card whose countdown IS the time left in the
# file. The mpv `path` guard keeps a stale context inert after Back —
# live TV playback never matches the queued episode's source.

_segments_lock = threading.Lock()
_segments_ctx: dict = {"src": None, "entry_uuid": None, "duration": 0.0,
                       "intro": None, "credits": None, "recap": None,
                       "next_payload": None, "credits_card_shown": False}


def set_playback_segments(*, src: str, entry_uuid: str, duration: float,
                          intro, credits, next_payload,
                          recap=None) -> None:
    with _segments_lock:
        _segments_ctx.update({
            "src": src, "entry_uuid": entry_uuid,
            "duration": float(duration or 0.0),
            "intro": intro, "credits": credits, "recap": recap,
            "next_payload": next_payload,
            "credits_card_shown": False,
        })


def credits_card_was_shown(entry_uuid: str) -> bool:
    """True when the credits-timed card already counted down during
    THIS episode's playback — the post-EOF up-next-card call then
    reports seconds=0 so the tuner rolls straight into the next
    episode instead of running a second countdown."""
    with _segments_lock:
        return bool(_segments_ctx.get("credits_card_shown")
                    and _segments_ctx.get("entry_uuid") == entry_uuid)


def _skip_intro_active() -> bool:
    with _overlay_lock:
        return time.monotonic() < _overlay_state["skip_intro"]["expires_at"]


def _segments_tick() -> None:
    """Position-driven overlay updates, run from every overlay/state
    poll. Cheap: three mpv property reads, only while the queued
    episode is actually the file mpv is playing."""
    with _segments_lock:
        ctx = dict(_segments_ctx)
    if not ctx["src"] or not (ctx["intro"] or ctx["credits"]
                              or ctx["recap"]):
        return
    try:
        if _mpv_get_property("path") != ctx["src"]:
            return
        pos = float(_mpv_get_property("time-pos") or 0.0)
        dur = float(_mpv_get_property("duration") or 0.0) \
            or ctx["duration"]
    except Exception:  # noqa: BLE001
        return
    now = time.monotonic()
    # Recap and intro share the one pill slot (they can't overlap —
    # the recap ends before the intro starts); recap checked first.
    pill = None
    recap = ctx["recap"]
    if recap and (recap[0] + 2.0) <= pos < (recap[1] - 3.0):
        pill = ("recap", float(recap[1]))
    intro = ctx["intro"]
    if pill is None and intro             and (intro[0] + 2.0) <= pos < (intro[1] - 3.0):
        pill = ("intro", float(intro[1]))
    if pill is not None:
        with _overlay_lock:
            _overlay_state["skip_intro"]["expires_at"] = now + 1.5
            _overlay_state["skip_intro"]["end_s"] = pill[1]
            _overlay_state["skip_intro"]["kind"] = pill[0]
    credits = ctx["credits"]
    if credits and ctx["next_payload"] and dur and pos >= credits[0]:
        # Re-marked every poll so the countdown tracks the VIDEO: the
        # number is the real time left in the file, and pausing the
        # episode freezes the card instead of letting it expire.
        _mark_up_next_overlay(
            seconds=max(1.5, dur - pos), **ctx["next_payload"])
        if not ctx["credits_card_shown"]:
            with _segments_lock:
                _segments_ctx["credits_card_shown"] = True


def _credits_skip_to_end() -> bool:
    """OK during the credits-timed card = next episode NOW. We seek to
    the file's last half-second instead of touching the tuner: EOF
    fires, the normal autoplay path runs, and the up-next-card call
    reports seconds=0 (card already counted down) → instant roll."""
    with _segments_lock:
        ctx = dict(_segments_ctx)
    if not (ctx["src"] and ctx["credits_card_shown"]):
        return False
    try:
        if _mpv_get_property("path") != ctx["src"]:
            return False
        dur = float(_mpv_get_property("duration") or 0.0)
        if dur <= 1.0:
            return False
        _mpv_set_property("time-pos", max(0.0, dur - 0.4))
        with _overlay_lock:
            _overlay_state["up_next"]["expires_at"] = \
                time.monotonic() + 1.0
        return True
    except Exception:  # noqa: BLE001
        return False


def _do_skip_intro() -> bool:
    """OK while the Skip Intro pill is up → jump to the intro's end."""
    with _overlay_lock:
        active = time.monotonic() < \
            _overlay_state["skip_intro"]["expires_at"]
        end_s = _overlay_state["skip_intro"]["end_s"]
        if active:
            _overlay_state["skip_intro"]["expires_at"] = 0.0
    if not active or end_s <= 0:
        return False
    try:
        _mpv_set_property("time-pos", float(end_s))
        return True
    except Exception:  # noqa: BLE001
        return False


def _parse_volume_response(resp: dict):
    """Pull (level:int, muted:bool) out of the messy _control_volume
    return dict. Volume strings are like '50%', 'MUTED (50%)', 'MUTE'.
    Best-effort; returns (0, False) if we can't parse."""
    raw = (resp or {}).get("volume") or ""
    if not isinstance(raw, str):
        return (0, False)
    upper = raw.upper()
    muted = "MUTE" in upper
    m = re.search(r"(\d+)\s*%", raw)
    level = int(m.group(1)) if m else 0
    return (level, muted)



# -----------------------------------------------------------------------------
# NOTE ON SYNC vs ASYNC HANDLERS
#
# Most endpoints in this router do blocking file I/O (/proc, /sys, status
# socket files) or run subprocesses (amixer, pactl, wpctl, systemctl). Those
# operations block the calling thread for the duration of the syscall.
#
# When a FastAPI handler is defined with `async def`, it runs directly on
# the uvicorn event loop. Any blocking syscall inside it stalls the ENTIRE
# server for that duration, serializing all concurrent requests.
#
# When a FastAPI handler is defined with plain `def`, FastAPI automatically
# runs it in the default threadpool, so concurrent requests get their own
# thread and the event loop stays responsive.
#
# The rule below is therefore simple: handlers and helpers that do blocking
# I/O are plain `def`, handlers that need to `await request.json()` (or any
# other real coroutine) are `async def`.
# -----------------------------------------------------------------------------


# ----- Command queue (player side: poll + result) ----------------------
# Operator enqueues at POST /system/clients/{host}/cmd (clients.py).
# Players poll here, execute locally, and POST the outcome back.
# See krevon/player_command_queue.py for the full architecture.


def _cmd_caller(request: Request):
    """(paired device id or None, allowed) for the command-queue routes.
    A paired TV (X-Krevon-Player-Token) is allowed and identified; an
    unpaired caller only while the household hasn't switched pairing
    enforcement on (as for the TVs' other calls to the master)."""
    from krevon import player_pairing
    player = player_pairing.player_from_request(request)
    if player is not None:
        return str(player.get("id") or "") or None, True
    return None, not player_pairing.enforced()


@router.get("/cmd/poll")
def cmd_poll(request: Request, host: str = ""):
    """Player polls master for any pending commands targeted at it.
    `host` is the player's stable hostname (same value it sends via
    X-Krevon-Player-Host on other master requests). Master matches
    against the target_host on each enqueued command, claims any
    pending matches atomically, and returns them.

    Only a paired TV gets commands (or any TV while pairing isn't
    enforced). The first paired TV to poll for a host owns it: naming
    another TV's hostname doesn't hand over that TV's commands
    (krevon/player_command_queue.py poll). An unpaired caller gets an
    empty list rather than an error, so a TV waiting to be paired
    polls quietly.
    """
    if not host:
        return {"commands": []}
    device_id, allowed = _cmd_caller(request)
    if not allowed:
        return {"commands": []}
    cmds = player_command_queue.poll(host, device_id=device_id)
    return {"commands": cmds}


@router.post("/cmd/{cmd_id}/result")
async def cmd_result(cmd_id: str, request: Request):
    """Player reports the outcome of a previously-claimed command.
    Body shape:
      { "result": {...}, "error": "string or null" }
    Both fields optional; presence of `error` flips status to
    `error`, otherwise the command goes `done`. Only the caller that
    claimed the command can report it: the same paired TV, or — for a
    command an unpaired TV claimed — one naming the same host in
    X-Krevon-Player-Host. Anything else is 404, as for an unknown id."""
    device_id, allowed = _cmd_caller(request)
    if not allowed:
        raise HTTPException(status_code=401, detail="pairing required")
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    result = body.get("result") if isinstance(body.get("result"), dict) else None
    error = body.get("error") if isinstance(body.get("error"), str) and body["error"] else None
    rec = player_command_queue.complete(
        cmd_id, result=result, error=error, device_id=device_id,
        host=request.headers.get("X-Krevon-Player-Host") or None)
    if rec is None:
        raise HTTPException(status_code=404, detail=f"Unknown command id {cmd_id}")
    return rec


@router.get("/disabled-channels")
def get_disabled_channels():
    """Return this box's per-player channel hide list. Mirrors the
    Mac player's `/player/disabled-channels` so the master-served
    portal page (player_channels.html) can use the same fetch on
    both platforms."""
    from krevon import player_settings_store
    return {"disabled_channels": player_settings_store.get_disabled_channels()}


@router.get("/audio-config")
def get_audio_config():
    """Loudness-leveling config for the on-device TV players. Open
    (M2M, no cookie) so a player can fetch this from MASTER at startup
    and decide whether to apply the loudnorm audio filter to its local
    libmpv, and at what LUFS target. This mirrors the browser-channel
    loudness leveling the broadcaster applies, so the whole house —
    browser viewers and the actual TVs — matches.

    Source of truth: master's main_config. `features.loudness` is the
    house-wide on/off (Features page, default on); the LUFS target is
    `livetv_loudness_target_lufs` (Live TV settings page, default -24 =
    US broadcast / CALM Act / ATSC A/85). Served from whichever box
    answers — players call master's URL, so they get master's values.
    """
    try:
        from krevon.station_io import StationIO
        cfg = StationIO().load_main_config() or {}
    except Exception:  # noqa: BLE001
        cfg = {}
    feats = cfg.get("features")
    enabled = bool(feats.get("loudness", True)) if isinstance(feats, dict) else True
    try:
        target = int(cfg.get("livetv_loudness_target_lufs", -24))
    except (TypeError, ValueError):
        target = -24
    # `af`: the finished mpv audio filter (audio_leveling), so players
    # apply whatever the house uses without a player release. Players
    # older than 2026-10-01 ignore it and build their own loudnorm.
    from krevon.audio_leveling import player_af
    return {"loudness_enabled": enabled, "loudness_target_lufs": target,
            "af": player_af(target) if enabled else ""}


@router.get("/channel-lock/status")
def channel_lock_status():
    """Does changing this box's hide list require a PIN? Lets the
    portal Player Channels page (+ the on-TV section) decide whether
    to prompt before editing. Parity with the Mac player."""
    from krevon import player_settings_store
    return {"pin_required": bool(player_settings_store.get_channel_lock_pin())}


@router.post("/channel-lock/pin")
async def channel_lock_set_pin(request: Request):
    """Set / change / clear the channel-lock PIN. Body:
    `{"old_pin": str|null, "new_pin": str}`. If a PIN is already
    set, old_pin must match (can't change a lock you can't open).
    Empty new_pin clears the gate. Parity with the Mac player."""
    from krevon import player_settings_store
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    current = player_settings_store.get_channel_lock_pin()
    if current:
        # Constant-time, and wrong guesses are limited per address — a
        # 4-digit PIN is 10,000 tries otherwise (release review 2026-11-28).
        import hmac as _hmac
        from krevon.server.api._rate_limit import client_ip as _cip
        ip = _cip(request)
        _CHANNEL_LOCK_LIMIT.check(ip)
        if not _hmac.compare_digest(str(body.get("old_pin") or ""), str(current)):
            _CHANNEL_LOCK_LIMIT.record(ip, ok=False)
            raise HTTPException(status_code=403, detail="current PIN incorrect")
        _CHANNEL_LOCK_LIMIT.record(ip, ok=True)
    new_pin = player_settings_store.set_channel_lock_pin(
        str(body.get("new_pin") or ""))
    return {"ok": True, "pin_set": bool(new_pin)}


# Wrong channel-lock PINs, per address: 6 misses in 10 minutes → 5 minutes out.
from krevon.server.api._rate_limit import AttemptLimiter as _AttemptLimiter  # noqa: E402
_CHANNEL_LOCK_LIMIT = _AttemptLimiter(
    max_failures=6, window_seconds=600, lockout_seconds=300,
    name="wrong channel-lock PIN",
)


@router.put("/disabled-channels")
async def put_disabled_channels(request: Request):
    """Replace this box's per-player channel hide list. Body:
    `{"disabled_channels": [int, ...]}`. Returns the cleaned, persisted
    list. Kicks off a station reload so the next ch+/- already honors
    the new list without waiting for the hourly refresh.

    Auth model (confirmed 2026-05-03): on a PLAYER box this is
    open — clients are LAN-trusted, no per-box login required, and
    "disable channels on this player" is a local trust action like
    Watch TV / Remote etc. On a MASTER box the same endpoint requires
    admin (master might gain a fleet-wide channel-control surface
    later; locking the surface server-side preserves that option).
    """
    from krevon import auth as _kauth
    try:
        from krevon.station_manager import StationManager as _SM
        role = (_SM().server_conf.get("role") or "").lower()
    except Exception:
        role = ""
    if role != "player":
        # Master / standalone: keep admin requirement
        user = _kauth.current_user_from_request(request)
        if user is None or user.role != "admin":
            raise HTTPException(status_code=403, detail="admin required")
    from krevon import player_settings_store
    # Channel-lock PIN gate (parity with the Mac player). If a
    # channel-lock PIN is set on this box, changing the hide list
    # requires it in the X-Krevon-Channel-Lock-Pin header — so a
    # kid can't un-hide via the portal. No PIN set → open
    # (back-compat). Does NOT gate tuning; hidden channels are
    # blocked from tuning regardless. Header (not body/query) so it
    # never lands in logs.
    configured_pin = player_settings_store.get_channel_lock_pin()
    if configured_pin:
        import hmac
        supplied = request.headers.get("X-Krevon-Channel-Lock-Pin", "")
        # Constant-time compare so repeated wrong-PIN attempts can't
        # leak the PIN prefix via response timing (same posture as the
        # X-Krevon-Media-Auth check in library.py).
        from krevon.server.api._rate_limit import client_ip as _cip
        _ip = _cip(request)
        _CHANNEL_LOCK_LIMIT.check(_ip)
        _pin_ok = hmac.compare_digest(str(supplied), str(configured_pin))
        _CHANNEL_LOCK_LIMIT.record(_ip, ok=_pin_ok)
        if not _pin_ok:
            raise HTTPException(
                status_code=403,
                detail="channel-lock PIN required or incorrect")
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    raw = body.get("disabled_channels")
    if not isinstance(raw, list):
        raise HTTPException(status_code=400, detail="disabled_channels must be an array")
    cleaned = []
    for v in raw:
        try:
            cleaned.append(int(v))
        except Exception:
            raise HTTPException(status_code=400, detail=f"non-integer channel: {v!r}")
    persisted = player_settings_store.set_disabled_channels(cleaned)
    # Best-effort: nudge the StationManager so the in-memory cache
    # picks up the new hide list. The tuner re-checks on every
    # tune-relative anyway, but reload-now keeps the guide page in
    # sync if the operator immediately switches to it.
    #
    # MUST run off the event loop AND not block the response:
    # _reload_stations() is a slow blocking disk+parse pass (>12s on
    # the living-room box). Calling it synchronously in this
    # `async def` froze the whole single-loop server until it
    # finished (confirmed live 2026-05-15; service-restart recovery).
    # Even `await asyncio.to_thread(...)` keeps the loop responsive
    # but still stalls THIS PUT's response for the full reload.
    # It's only a best-effort cache nudge — the tuner re-checks the
    # hide list on every tune-relative anyway — so fire it and
    # return immediately. The loop holds a strong ref to the task
    # until done (no mid-flight GC); the done-callback drains any
    # exception so asyncio doesn't log "exception never retrieved".
    # Same blocking-call class as override_regen_async /
    # scan_enrichment.
    try:
        _reload_task = asyncio.create_task(
            asyncio.to_thread(StationManager()._reload_stations))  # noqa: SLF001
        _reload_task.add_done_callback(lambda t: t.exception())
    except Exception:
        pass
    return {"disabled_channels": persisted}


# ----- System health (/player/info) --------------------------------------
# The remote's now-playing strip, the diagnostics page and the clients page
# all read these numbers. Each part answers on its own, so a box that hides
# one of them (no thermal sensor in a VM, no /proc on a Mac dev run) still
# reports the rest; a part it cannot read says "unavailable" instead.
_UNAVAILABLE = "unavailable"
_THERMAL_ZONE = "/sys/class/thermal/thermal_zone0/temp"


def _machine_identity() -> dict:
    probes = (("platform", platform.system),
              ("architecture", platform.machine),
              ("hostname", platform.node))
    try:
        return {key: probe() for key, probe in probes}
    except Exception:  # any probe failing hides the whole block
        return {"error": _UNAVAILABLE}


@router.get("/info")
def get_info():
    """Temperature, memory, CPU load and what kind of machine this is."""
    health: dict = {}
    for part in (_get_cpu_temperature, _get_memory_info, _get_cpu_info):
        health.update(part())
    health["system"] = _machine_identity()
    return health


def _celsius_from_vcgencmd():
    # Raspberry Pi firmware tool. It prints one line: temp=49.4'C
    if not shutil.which("vcgencmd"):
        return None
    line = subprocess.check_output(["vcgencmd", "measure_temp"], text=True)
    return float(line.split("=", 2)[1].split("'", 1)[0])


def _celsius_from_thermal_zone():
    # The kernel's own reading, in thousandths of a degree.
    with open(_THERMAL_ZONE) as zone:
        return int(zone.read().strip()) / 1000.0


_SENSORS_CPU_LABELS = ("Core 0", "CPU", "temp1")
_SENSORS_DEGREES = re.compile(r"([+-]?\d+\.?\d*)\s*°C")


def _celsius_from_lm_sensors():
    # lm-sensors lists every chip; the first line that names the CPU and
    # carries a reading wins.
    if not shutil.which("sensors"):
        return None
    for line in subprocess.check_output(["sensors"], text=True).split("\n"):
        if any(label in line for label in _SENSORS_CPU_LABELS):
            found = _SENSORS_DEGREES.search(line)
            if found:
                return float(found.group(1))
    return None


def _get_cpu_temperature():
    """The CPU temperature from the first source this box has, in the
    order a Pi, then any Linux, then a desktop with lm-sensors would
    have one."""
    sources = (("vcgencmd", _celsius_from_vcgencmd),
               ("thermal_zone", _celsius_from_thermal_zone),
               ("sensors", _celsius_from_lm_sensors))
    for name, read in sources:
        try:
            celsius = read()
        except Exception:
            continue
        if celsius is not None:
            return {"temperature_c": round(celsius, 1),
                    "temperature_f": round(celsius * 1.8 + 32),
                    "temp_source": name}
    return {"temperature": _UNAVAILABLE}


# /proc/meminfo fields we use, in the order a line is matched against them.
_MEMINFO_FIELDS = ("MemTotal:", "MemAvailable:", "MemFree:")
_GIB = 1024 ** 3


def _get_memory_info():
    """Memory in GB from /proc/meminfo. 'Available' is the kernel's
    MemAvailable (memory it can hand out without swapping); very old
    kernels lack it, and then plain MemFree stands in."""
    try:  # unreadable or oddly formatted: report it unavailable
        with open("/proc/meminfo") as meminfo:
            text = meminfo.read()
        kib = {}
        for line in text.split("\n"):
            field = next((name for name in _MEMINFO_FIELDS if name in line), None)
            if field:
                kib[field] = int(line.split()[1])
        total = kib.get("MemTotal:", 0) * 1024
        available = kib.get("MemAvailable:", 0) * 1024
        if available <= 0:
            available = kib.get("MemFree:", 0) * 1024
        used = total - available
        return {"memory": {
            "total_gb": round(total / _GIB, 1),
            "available_gb": round(available / _GIB, 1),
            "used_gb": round(used / _GIB, 1),
            "used_percent": round(used / total * 100, 1) if total > 0 else 0,
        }}
    except Exception:  # see above
        return {"memory": {"error": _UNAVAILABLE}}


def _get_cpu_info():
    """Core count and load average. 'load_percent' is the one-minute load
    spread over the cores, a rough busy-ness figure that needs no sampling."""
    try:  # without /proc/cpuinfo, assume a single core
        with open("/proc/cpuinfo") as cpuinfo:
            cores = cpuinfo.read().count("processor")
    except Exception:  # see above
        cores = 1
    try:  # the first three fields are the 1, 5 and 15 minute averages
        with open("/proc/loadavg") as loadavg:
            one, five, fifteen = (float(v) for v in loadavg.read().strip().split()[:3])
    except Exception:  # missing or short: only the core count is known
        return {"cpu": {"cores": cores, "load": _UNAVAILABLE}}
    return {"cpu": {
        "cores": cores,
        "load_1min": one,
        "load_5min": five,
        "load_15min": fifteen,
        "load_percent": round(one / cores * 100, 1) if cores > 0 else 0,
    }}


def _read_status_file() -> dict:
    """What the player last wrote to its status file, or an error entry
    the remotes know how to show. A half-written file is not hidden: it
    surfaces as a server error, as it always has."""
    path = StationManager().server_conf["status_socket"]
    if not path:
        return {"error": "Status socket is not configured."}
    try:
        with open(path, "r") as f:
            text = f.read()
    except FileNotFoundError:
        return {"error": "Status socket file not found."}
    return json.loads(text.strip())


@router.get("/status")
def get_player_status():
    base = _read_status_file()

    # Merge in adult-PIN-gate signals so the web remote (and iOS
    # remote) can show their own PIN entry UI when the player is
    # holding a tune. Only available on the Linux Qt player path —
    # the gate module lives under krevon/qt and only ticks when the
    # tuner thread is running. Standalone master returns the
    # default (no prompt active) since the gate snapshot defaults
    # to all-zeroes.
    try:
        from krevon.qt.adult_gate import AdultPinGate as _APG
        snap = _APG.shared().snapshot()
        base["adult_pin_prompt_active"] = bool(snap.get("prompt_active"))
        base["adult_pin_pending_channel"] = int(snap.get("pending_channel") or 0)
        base["adult_unlocked"] = bool(snap.get("unlocked"))
    except Exception:
        # On master / standalone where krevon.qt may not be importable
        # (no PySide6 in headless container), default to "no gate".
        base.setdefault("adult_pin_prompt_active", False)
        base.setdefault("adult_pin_pending_channel", 0)
        base.setdefault("adult_unlocked", False)
    # A search or a name being typed on a web screen: the phone remotes
    # show a typing box (krevon/typing_relay.py).
    # Only while one is open, so the status is as it always was otherwise.
    from krevon import typing_relay
    typing = typing_relay.state()
    if typing is not None:
        base["typing"] = typing
    return base


# ---- Typing from the phone (2026-12-07; docs/remote.md) ----

@router.post("/typing")
async def player_typing(request: Request):
    """The web screen's Krevon keyboard: what it asks for and what is
    typed ({kind, prompt, text, secure, length}); {} when it closed."""
    from krevon import typing_relay
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = None
    typing_relay.set_state(body if isinstance(body, dict) else None)
    return {"ok": True}


@router.get("/typing/inbox")
def player_typing_inbox(after: Optional[int] = None):
    """The keyboard's poll for the phone's words (newer than ``after``)."""
    from krevon import typing_relay
    return typing_relay.inbox(after)


@router.post("/text")
async def player_text(request: Request):
    """The phone remote's typing box: {"text": the whole of the words,
    "done": true to finish a name}. 409 when nothing takes typing."""
    from krevon import typing_relay
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = None
    if not isinstance(body, dict) or not isinstance(body.get("text"), str):
        raise HTTPException(status_code=400, detail='send {"text": …}')
    if not typing_relay.send(body["text"], bool(body.get("done"))):
        raise HTTPException(status_code=409, detail="nothing to type into")
    return {"ok": True}


@router.get("/status/queue_connected")
def get_connected(request: Request):
    """Whether this server has a player attached to send commands to."""
    return {"queue_connected": bool(request.app.state.player_command_queue)}

# ---------------------------------------------------------------
# Adult PIN gate control (web remote / iOS remote)
#
# The Linux Qt player's tuner thread holds a tune behind the gate
# when adult-loop channel is requested without an active unlock
# window. These endpoints let the web remote drive the gate over
# HTTP — same flow as the Mac player's /player/adult/* surface.
# Status fields (adult_pin_prompt_active etc.) are exposed via
# /player/status above so remotes know when to render their PIN UI.
# ---------------------------------------------------------------


@router.post("/adult/pin")
async def player_adult_pin(request: Request):
    """Body: {"pin": "1234"}. Validates against master via the
    AdultPinGate; on success the held tune resumes automatically
    (the tuner's wait loop notices the unlock + falls through to
    dispatch)."""
    try:
        from krevon.qt.adult_gate import AdultPinGate as _APG
    except Exception:
        raise HTTPException(status_code=503,
                            detail="adult gate unavailable on this server")
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Body must be JSON.")
    pin = (body or {}).get("pin")
    if not isinstance(pin, str) or len(pin) != 4 or not pin.isdigit():
        raise HTTPException(status_code=400, detail="PIN must be 4 digits.")
    master_url = (StationManager().server_conf.get("master_url") or "").strip()
    ok = _APG.shared().submit_pin(master_url, pin)
    return {"ok": ok}


@router.post("/adult/lock")
def player_adult_lock():
    try:
        from krevon.qt.adult_gate import AdultPinGate as _APG
    except Exception:
        raise HTTPException(status_code=503, detail="adult gate unavailable")
    _APG.shared().lock_now()
    return {"ok": True}


@router.post("/adult/cancel")
def player_adult_cancel():
    try:
        from krevon.qt.adult_gate import AdultPinGate as _APG
    except Exception:
        raise HTTPException(status_code=503, detail="adult gate unavailable")
    _APG.shared().cancel_prompt()
    return {"ok": True}


# On-TV Settings overlay (Linux Qt player). The Sofabaton Menu key
# is mapped (linux/sofabaton_u2_bridge/bridge.py) to POST these.
# Flips SettingsState.shared(); settings_bridge.py polls it and the
# QML SettingsOverlay re-renders. 503 on a non-Qt role so a
# stray call on master is a clean no-op.
@router.post("/settings/toggle")
@router.get("/settings/toggle")
def player_settings_toggle(request: Request):
    # The API runs in a SEPARATE process from the Qt GUI (see
    # krevon_player_qt.py: multiprocessing.Process). A per-process
    # SettingsState singleton flipped here would NOT be the one the
    # GUI-side SettingsBridge polls. Enqueue a command instead —
    # the tuner (a thread in the GUI process) consumes it and flips
    # the GUI-process SettingsState, exactly how /channels/guide
    # reaches the tuner. Best-effort: no queue (non-player role) →
    # clean no-op.
    q = getattr(request.app.state, "player_command_queue", None)
    if q is None:
        raise HTTPException(status_code=503, detail="settings overlay unavailable")
    q.put({"command": "settings_toggle"})
    return {"ok": True}


@router.post("/settings/dismiss")
def player_settings_dismiss(request: Request):
    q = getattr(request.app.state, "player_command_queue", None)
    if q is None:
        raise HTTPException(status_code=503, detail="settings overlay unavailable")
    q.put({"command": "settings_dismiss"})
    return {"ok": True}


def _get_current_channel():
    """Read the current channel from the status socket. Used by the
    relative-tune readback and by the digit-buffer code to seed
    prev-channel history. Returns None if status isn't readable."""
    try:
        status_socket = StationManager().server_conf.get("status_socket")
        if not status_socket:
            return None
        with open(status_socket, "r") as f:
            data = json.loads(f.read().strip())
        ch = data.get("channel_number")
        return int(ch) if ch is not None else None
    except (OSError, ValueError, json.JSONDecodeError):
        return None


def _get_current_network() -> Optional[str]:
    """Current channel's network_name from the status socket (the tuner
    writes network_name + channel_number on every tune). None if
    unreadable. Used to ask master for the music-video strap state."""
    try:
        status_socket = StationManager().server_conf.get("status_socket")
        if not status_socket:
            return None
        with open(status_socket, "r") as f:
            data = json.loads(f.read().strip())
        net = data.get("network_name")
        return str(net) if net else None
    except (OSError, ValueError, json.JSONDecodeError):
        return None


# Music-video strap state, fetched from master for the current channel and
# cached briefly so the 4Hz overlay poll doesn't hammer master. The on-
# device player is wall-clock-synced to the schedule, so lag=0: master's
# schedule-clock answer matches what's on screen. Returns the block the
# overlay payload embeds: {visible, strap_url(absolute)}.
_MV_STRAP_CACHE = {"at": 0.0, "net": None, "value": {"visible": False, "strap_url": ""}}
_MV_STRAP_CACHE_TTL = 1.0
_MV_STRAP_LOCK = threading.Lock()


def _mv_strap_for_current() -> dict:
    net = _get_current_network()
    if not net:
        return {"visible": False, "strap_url": ""}
    now = time.monotonic()
    with _MV_STRAP_LOCK:
        c = _MV_STRAP_CACHE
        if c["net"] == net and (now - c["at"]) < _MV_STRAP_CACHE_TTL:
            return c["value"]
    try:
        conf = StationManager().server_conf or {}
    except Exception:
        conf = {}
    master_url = (conf.get("master_url") or "").strip().rstrip("/")
    if not master_url:
        port = listen_port.port(conf)
        master_url = f"http://127.0.0.1:{port}"
    out = {"visible": False, "strap_url": ""}
    try:
        import requests
        r = requests.get(
            f"{master_url}/system/now-showing/strap",
            params={"network_name": net, "lag": 0}, timeout=1.5)
        if r.ok:
            st = r.json() or {}
            if st.get("show") and st.get("strap_url"):
                out = {"visible": True,
                       "strap_url": master_url + st["strap_url"]}
    except Exception:
        pass
    with _MV_STRAP_LOCK:
        _MV_STRAP_CACHE.update({"at": now, "net": net, "value": out})
    return out


def _record_direct_tune(new_channel: int) -> None:
    """Rotate the prev-channel history to reflect a tune to a known
    channel number. Called by every route that knows the post-tune
    channel directly: digit-commit, /channels/{N}, /channels/ppv,
    /channels/prev_channel. up/down go through _schedule_relative_readback
    instead.

    No-op if new == last (avoids degrading prev to the current channel
    on /commands/reload-style same-channel re-tunes).
    """
    global _last_tuned_channel, _previously_tuned_channel
    with _channel_state_lock:
        if _last_tuned_channel != new_channel:
            _previously_tuned_channel = _last_tuned_channel
            _last_tuned_channel = new_channel


def _schedule_relative_readback() -> None:
    """For up/down tunes — wait briefly for the QT side to apply
    the relative tune, then read the new channel from the status
    socket and rotate history with it. Fire-and-forget; failure
    just means prev-channel won't recall the up/down result this
    one time."""
    def _readback():
        ch = _get_current_channel()
        if ch is not None:
            _record_direct_tune(ch)
    t = threading.Timer(_RELATIVE_TUNE_READBACK_DELAY, _readback)
    t.daemon = True
    t.start()


def _write_channel_command(command: dict) -> None:
    """Hand a tune to the player. The Qt tuner watches the channel socket
    file and acts on the JSON it finds there: {"command": "direct",
    "channel": N}, or "up" / "down" with channel -1. Write errors are left
    to the caller."""
    with open(StationManager().server_conf["channel_socket"], "w") as f:
        f.write(json.dumps(command))


def _tune_to_channel_direct(channel: int) -> bool:
    """Tune to a channel number if a station has it, and remember it for
    the last-channel button. False (and nothing sent) when no station
    does."""
    if StationManager().station_by_channel(channel) is None:
        return False
    _write_channel_command({"command": "direct", "channel": channel})
    _record_direct_tune(channel)
    return True


def _commit_digit_buffer():
    """Flush the digit buffer and tune. Called by the auto-flush
    timer and by the explicit /channels/commit route. Returns the
    channel that was tuned to, or None on any failure (empty
    buffer, non-numeric, station doesn't exist)."""
    global _digit_buffer, _digit_buffer_timer
    with _channel_state_lock:
        if _digit_buffer_timer is not None:
            _digit_buffer_timer.cancel()
            _digit_buffer_timer = None
        raw = _digit_buffer
        _digit_buffer = ""
    # Hide the digit overlay immediately on commit so it disappears
    # the moment the channel actually changes — matches the visual
    # of an old TV (digits show, commit fires, channel changes,
    # digits clear).
    _hide_digits_overlay()
    try:
        channel = int(raw)
    except ValueError:
        return None
    if channel <= 0:
        return None
    if not _tune_to_channel_direct(channel):
        return None
    return channel


_CHANNEL_WORDS_HELP = "Invalid channel command. Use a number, 'up', or 'down'."


@router.get("/channels/{channel}")
def player_channel(channel: str):
    """A number tunes straight to it (not checked against the station
    list, unlike number-pad entry); 'up' and 'down' step through the
    line-up."""
    if channel in ("up", "down"):
        command = {"command": channel, "channel": -1}
    elif channel.isnumeric():
        command = {"command": "direct", "channel": int(channel)}
    else:
        return {"error": _CHANNEL_WORDS_HELP}
    _write_channel_command(command)

    # A direct tune knows where it lands; a step does not until the tuner
    # has moved, so that one is read back from the status file shortly after.
    if command["command"] == "direct":
        _record_direct_tune(command["channel"])
    else:
        _schedule_relative_readback()
    return {"command": command}


@router.post("/channels/guide")
def show_guide(request: Request):
    """Show the Guide."""
    request.app.state.player_command_queue.put({"command": "guide"})
    # The player picks the Guide's channel itself, so read back where it
    # landed, as for up/down.
    _schedule_relative_readback()
    return {"status": "ok"}


def _adult_pin_active() -> bool:
    """True when the adult-PIN overlay is up and waiting for digits.
    Used by /channels/digit to redirect input from the channel
    buffer to the PIN buffer so a TV-remote / web-remote user
    doesn't accidentally tune to a 4-digit channel while trying
    to enter their PIN."""
    try:
        from krevon.qt.adult_gate import AdultPinGate as _APG
        return bool(_APG.shared().snapshot().get("prompt_active"))
    except Exception:
        return False


def _route_digit_to_pin(digit: int) -> str:
    """Append digit to the PIN buffer; submit when 4 digits arrive.
    Returns the post-append buffer for the response. submit_pin runs
    in a worker thread so the route returns immediately."""
    from krevon.qt.adult_gate import AdultPinGate as _APG
    buf = _APG.shared().append_pin_digit(digit)
    if len(buf) == 4:
        master_url = (StationManager().server_conf.get("master_url") or "").strip()
        threading.Thread(
            target=lambda: _APG.shared().submit_pin(master_url, buf),
            daemon=True,
            name="api-pin-submit",
        ).start()
    return buf


@router.post("/channels/digit/{digit}")
def channels_digit(digit: int):
    """Append a digit to the channel-entry buffer. Auto-flushes
    after _DIGIT_FLUSH_TIMEOUT seconds of silence; explicit flush
    via /channels/commit. Wired to the U2 number-pad.

    Adult PIN gate: when the gate's prompt is active, digits flow
    to the PIN buffer instead of the channel buffer (so the user's
    PIN entry on the TV remote doesn't try to tune to channel 1234).
    Auto-submits when 4 digits accumulate.
    """
    global _digit_buffer, _digit_buffer_timer
    if not (0 <= digit <= 9):
        raise HTTPException(status_code=400, detail="digit must be 0-9")

    if _adult_pin_active():
        buf = _route_digit_to_pin(digit)
        return {"buffer": "", "routed": "pin", "pin_buffer_len": len(buf)}

    with _channel_state_lock:
        _digit_buffer += str(digit)
        if _digit_buffer_timer is not None:
            _digit_buffer_timer.cancel()
        # Threading.Timer fires the callback on a worker thread,
        # which is fine — _commit_digit_buffer takes its own lock.
        _digit_buffer_timer = threading.Timer(
            _DIGIT_FLUSH_TIMEOUT, _commit_digit_buffer
        )
        _digit_buffer_timer.daemon = True
        _digit_buffer_timer.start()
        snapshot = _digit_buffer
    # Mark overlay outside the channel_state_lock so we don't hold
    # two locks across calls. Same reasoning as the other overlay
    # marks — they take their own lock briefly.
    _mark_digits_overlay(snapshot)
    return {"buffer": snapshot}


@router.post("/channels/commit")
def channels_commit():
    """Flush the channel-entry buffer immediately and tune. Wired
    to the U2's E button. 404 if the buffer is empty / invalid /
    the assembled channel doesn't resolve."""
    channel = _commit_digit_buffer()
    if channel is None:
        raise HTTPException(
            status_code=404,
            detail="buffer empty / invalid / channel not found",
        )
    return {"command": "commit", "channel": channel}


@router.post("/channels/prev_channel")
def channels_prev_channel():
    """Toggle to the previously-tuned channel — TV "Last" semantics.
    Repeated calls toggle between the two most recent channels."""
    with _channel_state_lock:
        prev = _previously_tuned_channel
    if prev is None:
        raise HTTPException(status_code=404, detail="no previous channel")
    if not _tune_to_channel_direct(prev):
        raise HTTPException(
            status_code=404,
            detail=f"previous channel {prev} no longer in catalog",
        )
    return {"command": "prev_channel", "channel": prev}


@router.post("/channels/ppv")
def channels_ppv():
    """Tune to the configured PPV channel. Mirrors /ppv/back so
    TV-remote shortcuts hit a stable endpoint instead of hardcoding
    the channel number.

    Idempotent on the same-channel case — pressing the PPV remote
    button while already on PPV would otherwise tear down + reload
    the WebChannel page, briefly going black. Caught by code-review
    pass 2026-05-03.
    """
    channel = _resolve_ppv_back_channel()
    try:
        if _get_current_channel() == channel:
            return {"command": "ppv", "channel": channel}
    except Exception:
        pass
    if not _tune_to_channel_direct(channel):
        raise HTTPException(
            status_code=404,
            detail=f"no station on PPV channel {channel}",
        )
    return {"command": "ppv", "channel": channel}

def _is_playing_ppv() -> bool:
    """True if the QT status socket says a PPV movie is active.
    Mirrors PlaybackController.isPlayingPPV on the Mac player so the
    /commands/stop branch behaves identically across platforms."""
    try:
        status_socket = StationManager().server_conf.get("status_socket")
        if not status_socket:
            return False
        with open(status_socket, "r") as f:
            data = json.loads(f.read().strip())
        return data.get("content_type") == "ppv"
    except (OSError, ValueError, json.JSONDecodeError):
        return False


def _is_playing_tvshow() -> bool:
    """True if the status socket says a TV Shows episode (or other
    one-shot library entry played natively from the on-TV channel) is
    active. Gets the same pause / seek / transport-overlay treatment as
    PPV — both are single-file playback with real seek semantics."""
    try:
        status_socket = StationManager().server_conf.get("status_socket")
        if not status_socket:
            return False
        with open(status_socket, "r") as f:
            data = json.loads(f.read().strip())
        return data.get("content_type") == "tvshow"
    except (OSError, ValueError, json.JSONDecodeError):
        return False


def _is_music_channel() -> bool:
    """True if the current channel is the on-demand music web
    station (status socket says content_type=web AND that channel's
    station conf has web_app=='music'). Lets the remote's Play/Pause
    + FF/RW drive music playback the same way they drive PPV —
    without the bridge needing per-channel knowledge."""
    try:
        sm = StationManager()
        status_socket = sm.server_conf.get("status_socket")
        if not status_socket:
            return False
        with open(status_socket, "r") as f:
            data = json.loads(f.read().strip())
        if data.get("content_type") != "web":
            return False
        ch = data.get("channel_number")
        if ch is None:
            return False
        st = sm.station_by_channel(int(ch))
        return bool(st and st.get("web_app") == "music")
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return False


def _status_channel_number():
    """The channel the player's status file says it is on (as written,
    not converted), or None when the file cannot be read."""
    try:
        with open(StationManager().server_conf.get("status_socket"), "r") as f:
            return json.loads(f.read().strip()).get("channel_number")
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return None


def _tune_back_to(channel: int, status: str):
    _write_channel_command({"command": "direct", "channel": channel})
    _record_direct_tune(channel)
    return {"status": status, "channel": channel}


@router.get("/commands/stop")
@router.post("/commands/stop")
def player_stop(request: Request):
    """Stop. What that means depends on what is playing:

    - a PPV movie: back to the PPV browse channel, as /ppv/back does and as
      the Mac player's Stop does; otherwise the viewer is left on a stopped
      movie with nothing on screen to get out of it;
    - a TV Shows episode (or other native playback started from a web
      channel): back to the channel it was started from, which the status
      file still names;
    - anything else is live TV, and Stop does nothing there, as on a real
      TV (2026-12-06: "stop should never do anything on live tv").
      From 2026-12-03 it stopped the picture and looped the off-air
      pattern, which on a channel without off-air hours was the shipped
      test card with the Krevon mark; before that it sent "exit" and
      left the TV frozen.
    """
    if _is_playing_ppv():
        channel = _resolve_ppv_back_channel()
        logger.info("[PPV] commands/stop → tune-to-PPV channel %s", channel)
        return _tune_back_to(channel, "ppv_back")

    if _is_playing_tvshow():
        channel = _status_channel_number()
        if channel is not None:
            logger.info("[TV] commands/stop → tune-to-channel %s", channel)
            return _tune_back_to(int(channel), "tvshow_back")

    # Live TV: nothing to stop. Never "exit" (that closes the player).
    return {"status": "ignored", "reason": "live channel"}


@router.get("/commands/reload")
@router.post("/commands/reload")
def player_reload(request: Request):
    """Tell the running player to clear its in-memory schedule cache
    and re-read from the database. Used by player boxes after the
    DB sync script copies a fresh DB from the master — lets the
    player pick up new schedule blocks without a restart, so users
    watching a show aren't interrupted."""
    command_queue = getattr(request.app.state, "player_command_queue", None)
    if command_queue is None:
        return {"status": "no_queue", "detail": "player command queue not available"}
    command_queue.put({"command": "reload_data"})
    return {"status": "reload_queued"}

# What a ticker request may set, with what the player uses when it is left out.
_TICKER_DEFAULTS = (("message", ""), ("header", "Krevon"),
                    ("style", "krevon"), ("iterations", 2))


@router.post("/ticker")
async def show_ticker(request: Request):
    """Scroll a message across the bottom of the screen. Fields the body
    does not set fall back to the defaults above; anything else in the
    body is ignored."""
    body = await request.json()
    command = {"command": "ticker"}
    command.update((key, body.get(key, default)) for key, default in _TICKER_DEFAULTS)
    request.app.state.player_command_queue.put(command)
    return {"status": "success"}


def _volume_press(action: str):
    # Change the volume, then raise the on-screen volume bar with the
    # level the sound system reported back.
    answer = _control_volume(action)
    _mark_volume_overlay(*_parse_volume_response(answer))
    return answer


def _volume_windows(action: str) -> dict:
    """Change the Windows master volume directly (krevon/windows_volume.py)
    and answer with the new level, so the player shows its own volume bar
    as on Linux (2026-11-30). It used to press the keyboard's volume keys
    for the remote: Windows then showed its own pop-up, and the level never
    came back."""
    from krevon import windows_volume
    try:
        level, muted = windows_volume.press(action)
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"Windows volume: {e}")
    shown = f"MUTED ({level}%)" if muted else f"{level}%"
    return {"status": "success", "action": action, "system": "windows",
            "volume": shown, "message": f"Volume {shown}"}


@router.get("/volume/up")
@router.post("/volume/up")
def volume_up():
    """Five percent louder, never past 100%."""
    return _volume_press("up")


@router.get("/volume/down")
@router.post("/volume/down")
def volume_down():
    """Five percent quieter."""
    return _volume_press("down")


@router.get("/volume/mute")
@router.post("/volume/mute")
def volume_mute():
    """Mute, or unmute if already muted."""
    return _volume_press("mute")


_WEB_KEY_ALLOWED = {
    "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight",
    "Enter", "Escape",
    "PageUp", "PageDown",
}


@router.post("/web_key/{key_name}")
def player_web_key(key_name: str, request: Request):
    """Forward a synthetic keyboard event to whichever WebView is
    currently active (PPV browse, games browse, guide).

    The Sofabaton U2 evdev bridge takes exclusive ownership of the
    keyboard device — it has to, otherwise digit/letter keys would
    leak out as text typing into focused desktop windows. That
    means the WebView never sees the U2's arrows / OK / Back as
    native key events. This endpoint plugs the gap: the bridge
    POSTs `/player/web_key/ArrowUp` etc. and the QT side dispatches
    a JS KeyboardEvent into the loaded page so PPV and games
    browse handlers respond as if the user typed it.

    Allowed-list intentionally narrow — accept the navigation +
    confirm / back + page-flip set, nothing else.
    """
    if key_name not in _WEB_KEY_ALLOWED:
        raise HTTPException(
            status_code=400,
            detail=f"key must be one of: {sorted(_WEB_KEY_ALLOWED)}",
        )
    # Back (Escape) during native single-file playback exits the video.
    # The webview is HIDDEN while mpv plays a TV Shows episode / PPV movie,
    # so forwarding the key would be a no-op — instead route it to the same
    # channel-return Stop performs. Back is more intuitive than
    # the dedicated Stop button for "get me out of this video". Only Escape
    # is intercepted; arrows/Enter/PageUp/Down still forward normally (and
    # during webview browsing Escape forwards as before, since neither
    # playback predicate is true then).
    # While the "your server has an update" card is up, OK and Back are
    # its (krevon/qt/server_notice.py): straight to the tuner, which
    # dismisses it, never to the show or the pills underneath.
    from krevon.qt import server_notice as _server_notice
    from krevon.qt import settings_state as _settings_state
    # Settings open on the TV has the remote too: its Back closes Settings
    # and its OK picks the row, never Stop or Skip Intro on the show under
    # it (2026-12-03). The tuner hands the key to Settings.
    notice_up = _server_notice.flag_up() or _settings_state.flag_up()
    if not notice_up and key_name == "Escape" and (_is_playing_tvshow() or _is_playing_ppv()):
        return player_stop(request)
    # OK during the Up Next countdown card → skip the wait and play the
    # next episode now. The card is rendered while mpv sits idle at the
    # finished episode's end (webview hidden), so a forwarded web_key
    # would be a no-op; instead signal the tuner's countdown loop. (Back
    # is already handled above via the tvshow Stop → channel re-tune,
    # which the countdown loop reads as a cancel.)
    # OK while the Skip Intro pill is up → jump past the detected
    # intro. Checked before the up-next gate (they can't overlap:
    # the pill lives at the episode's head, the card at its tail).
    if not notice_up and key_name == "Enter" and _skip_intro_active():
        if _do_skip_intro():
            return {"ok": True, "key": key_name, "skip_intro": "done"}
    if not notice_up and key_name == "Enter" and _up_next_active():
        # Credits-timed card (episode still playing): OK = next
        # episode NOW, via a seek to the file's end — EOF fires and
        # the normal autoplay path rolls immediately.
        if _credits_skip_to_end():
            return {"ok": True, "key": key_name, "up_next": "now"}
        command_queue = request.app.state.player_command_queue
        if command_queue is not None:
            command_queue.put({"command": "up_next_now"})
        return {"ok": True, "key": key_name, "up_next": "now"}
    command_queue = request.app.state.player_command_queue
    if command_queue is None:
        raise HTTPException(status_code=503, detail="player command queue unavailable")
    command_queue.put({"command": "web_key", "key": key_name})
    return {"ok": True, "key": key_name}


@router.get("/overlay/state")
def overlay_state():
    """Snapshot of the in-player overlay state (transport / volume /
    CC toast). Polled by the Qt player at ~4Hz to drive its overlay
    widgets. Each section reports `visible` based on its own TTL —
    no client-side timer logic needed.

    Transport section also reads live mpv position/duration/pause so
    the Qt overlay's progress bar can render without a second RPC.
    """
    now = time.monotonic()
    _wx_kick_refresh_if_stale()
    # Position-driven segment overlays (Skip Intro pill + credits-timed
    # Up Next) refresh BEFORE the state is read, so each poll reports
    # the markers as of mpv's current position.
    try:
        _segments_tick()
    except Exception:  # noqa: BLE001
        pass
    with _overlay_lock:
        t = dict(_overlay_state["transport"])
        v = dict(_overlay_state["volume"])
        s = dict(_overlay_state["subtitles"])
        d = dict(_overlay_state["digits"])
        b = dict(_overlay_state["info_banner"])
        u = dict(_overlay_state["up_next"])
        si = dict(_overlay_state["skip_intro"])
        sq = dict(_overlay_state["squeeze"])
        cu = dict(_overlay_state["coming_up"])

    transport_visible = now < t["expires_at"]
    seek_hint_visible = now < t["seek_hint_expires"]
    volume_visible = now < v["expires_at"]
    subtitles_visible = now < s["expires_at"]
    digits_visible = now < d["expires_at"]
    info_banner_visible = now < b["expires_at"]
    up_next_visible = now < u["expires_at"]
    # Ceil so the card reads "10" for the whole first second, "9" for
    # the next, … "1", then hides at 0 — a clean tick-down.
    _un_left = u["expires_at"] - now
    up_next_remaining = (int(_un_left) + (1 if _un_left > int(_un_left) else 0)) \
        if up_next_visible else 0

    transport_payload = {"visible": transport_visible}
    if transport_visible:
        # Live read so the bar fill stays current between marks.
        try:
            paused = bool(_mpv_get_property("pause"))
            position = _mpv_get_property("time-pos") or 0
            duration = _mpv_get_property("duration") or 0
            transport_payload.update({
                "paused": paused,
                "position_seconds": float(position),
                "duration_seconds": float(duration),
                "seek_hint": t["seek_hint"] if seek_hint_visible else 0,
            })
        except Exception:
            transport_payload.update({
                "paused": False,
                "position_seconds": 0.0,
                "duration_seconds": 0.0,
                "seek_hint": 0,
            })

    return {
        "transport": transport_payload,
        "volume": {
            "visible": volume_visible,
            "level": v["level"] if volume_visible else 0,
            "muted": v["muted"] if volume_visible else False,
        },
        "subtitles": {
            "visible": subtitles_visible,
            "on": s["on"] if subtitles_visible else False,
            "track_label": s["track_label"] if subtitles_visible else None,
        },
        "digits": {
            "visible": digits_visible,
            "buffer": d["buffer"] if digits_visible else "",
        },
        "weather_alert": _wx_overlay_payload(),
        "info_banner": {
            "visible": info_banner_visible,
            "channel_number": b["channel_number"] if info_banner_visible else 0,
            "network_name": b["network_name"] if info_banner_visible else "",
            "show_title": b["show_title"] if info_banner_visible else "",
            "season_number": b["season_number"] if info_banner_visible else 0,
            "episode_number": b["episode_number"] if info_banner_visible else 0,
            "episode_title": b["episode_title"] if info_banner_visible else "",
            "description": b["description"] if info_banner_visible else "",
            "image_url": b["image_url"] if info_banner_visible else "",
            "is_new": b["is_new"] if info_banner_visible else False,
        },
        # "Skip Intro"/"Skip Recap" pill (TV Shows, inside a
        # detected intro or recap window).
        "skip_intro": {
            "visible": now < si["expires_at"],
            "kind": si.get("kind") or "intro",
        },
        # "Up Next" autoplay countdown card (TV Shows episode end).
        "up_next": {
            "visible": up_next_visible,
            "seconds_remaining": up_next_remaining,
            "total_seconds": u["total_seconds"] if up_next_visible else 0,
            "show_title": u["show_title"] if up_next_visible else "",
            "season_number": u["season_number"] if up_next_visible else 0,
            "episode_number": u["episode_number"] if up_next_visible else 0,
            "episode_title": u["episode_title"] if up_next_visible else "",
            "still_url": u["still_url"] if up_next_visible else "",
        },
        # MTV-style music-video info strap. Computed from master's
        # schedule clock for the current channel (cached ~1s); the QML
        # overlay fades the PNG in during the first/last seconds of a
        # classified music video.
        "mv_strap": _mv_strap_for_current(),
        # Squeezed end credits (live channels, per-station opt-in).
        "squeeze": ({"visible": True,
                     **{k: v for k, v in sq.items() if k != "expires_at"}}
                    if now < sq["expires_at"] else {"visible": False}),
        # "Coming up next" corner during a Station ID.
        "coming_up": ({"visible": True, "show_title": cu["show_title"],
                       "starts_at": cu["starts_at"]}
                      if now < cu["expires_at"] and cu["show_title"]
                      else {"visible": False}),
    }


def _tvshow_info_banner_from_status() -> Optional[dict]:
    """Banner the natively-playing TV Shows episode, if there is one.

    Reads the status socket (the tuner stamps content_type=tvshow +
    entry_uuid while an on-demand episode plays), looks the episode up
    in the local library replica, and bumps the info-banner overlay
    with show / SxxEyy / episode title / description / episode still.
    Returns the route response dict, or None when no native episode is
    active (caller falls through to the schedule-based path)."""
    try:
        sm = StationManager()
        path = sm.server_conf.get("status_socket")
        if not path:
            return None
        with open(path, "r", encoding="utf-8") as fh:
            now = json.loads(fh.read().strip()) or {}
    except (OSError, ValueError):
        return None
    if now.get("content_type") != "tvshow" or not now.get("entry_uuid"):
        return None

    try:
        import sqlite3 as _sq
        from krevon import db_util as _dbu
        from krevon.library_io import LibraryIO
        with _dbu.connect_db(LibraryIO().db_path) as conn:
            conn.row_factory = _sq.Row
            row = conn.execute(
                "SELECT show_title, season_number, episode_number,"
                "       episode_title, episode_overview,"
                "       episode_still_path, title"
                "  FROM library_entries WHERE uuid = ? LIMIT 1",
                (now["entry_uuid"],)).fetchone()
    except Exception:  # noqa: BLE001
        row = None
    if row is None:
        return None

    # Resolve the episode still for the QML Image (mirrors
    # show_tv.html's resolveImg): absolute URLs pass through, site
    # paths hit this box's own server (which proxies to the master),
    # anything else is a TMDB path fragment for the public CDN.
    still = (row["episode_still_path"] or "").strip()
    image_url = ""
    if still:
        if still.startswith("http://") or still.startswith("https://"):
            image_url = still
        elif (still.startswith("/library/") or still.startswith("/static/")
                or still.startswith("/media/")):
            try:
                port = listen_port.port(StationManager().server_conf)
            except Exception:  # noqa: BLE001
                port = listen_port.port()
            image_url = f"http://127.0.0.1:{port}{still}"
        else:
            frag = still if still.startswith("/") else "/" + still
            image_url = f"https://image.tmdb.org/t/p/w500{frag}"

    _mark_info_banner_overlay(
        channel_number=int(now.get("channel_number") or 0),
        network_name=now.get("network_name") or "TV Shows",
        show_title=row["show_title"] or row["title"] or "",
        season_number=int(row["season_number"] or 0),
        episode_number=int(row["episode_number"] or 0),
        episode_title=row["episode_title"] or "",
        description=row["episode_overview"] or "",
        image_url=image_url,
    )
    return {"ok": True, "source": "tvshow"}


def _master_url_for(path: str) -> str:
    """A master-relative asset path ("runtime/channel_logos/x.png") as an
    absolute URL the QML Image can fetch (same rule as the info banner)."""
    path = (path or "").strip()
    if not path or path.startswith(("http://", "https://")):
        return path
    try:
        sm = StationManager()
        master_url = (sm.server_conf.get("master_url") or "").strip().rstrip("/")
        if not master_url:
            master_url = f"http://127.0.0.1:{listen_port.port(sm.server_conf)}"
    except Exception:  # noqa: BLE001
        master_url = f"http://127.0.0.1:{listen_port.port()}"
    return f"{master_url}{'' if path.startswith('/') else '/'}{path}"


@router.post("/overlay/squeeze")
async def set_squeeze(request: Request):
    """The tuner raises (on=true, seconds=airtime left in the entry, plus
    what's up next) or drops (on=false) the squeezed-credits panel."""
    body = await request.json()
    with _overlay_lock:
        sq = _overlay_state["squeeze"]
        if not body.get("on"):
            sq["expires_at"] = 0.0
            return {"ok": True, "visible": False}
        secs = max(0.0, min(600.0, float(body.get("seconds") or 0)))
        body = dict(body)
        body["channel_logo"] = _master_url_for(body.get("channel_logo") or "")
        for k in ("show_title", "episode_title", "still_url",
                  "channel_logo", "network_name", "starts_at"):
            sq[k] = str(body.get(k) or "")
        for k in ("season_number", "episode_number", "channel_number"):
            try:
                sq[k] = int(body.get(k) or 0)
            except (TypeError, ValueError):
                sq[k] = 0
        lineup = body.get("lineup") or []
        sq["lineup"] = [{"time": str(x.get("time") or ""),
                         "title": str(x.get("title") or ""),
                         "ep": str(x.get("ep") or "")}
                        for x in lineup if isinstance(x, dict)][:8]
        sq["expires_at"] = time.monotonic() + secs
    return {"ok": True, "visible": secs > 0}


@router.post("/overlay/coming_up")
async def set_coming_up(request: Request):
    """The tuner raises (on=true, seconds=the Station ID's airtime left,
    show_title, starts_at) or drops (on=false) the "Coming up next"
    corner shown over a Station ID. With "gen", a request older than the
    newest one seen is ignored (an "on" that lands after its "off")."""
    body = await request.json()
    try:
        gen = int(body.get("gen")) if body.get("gen") is not None else None
    except (TypeError, ValueError):
        gen = None
    with _overlay_lock:
        cu = _overlay_state["coming_up"]
        if gen is not None:
            if gen < int(cu.get("gen") or 0):
                return {"ok": True, "visible": False, "stale": True}
            cu["gen"] = gen
        if not body.get("on"):
            cu["expires_at"] = 0.0
            return {"ok": True, "visible": False}
        try:
            secs = max(0.0, min(600.0, float(body.get("seconds") or 0)))
        except (TypeError, ValueError):
            secs = 0.0
        cu["show_title"] = str(body.get("show_title") or "")[:200]
        cu["starts_at"] = str(body.get("starts_at") or "")[:20]
        cu["expires_at"] = time.monotonic() + secs
    return {"ok": True, "visible": secs > 0 and bool(cu["show_title"])}


@router.post("/info_banner")
async def trigger_info_banner(request: Request):
    """Trigger or re-trigger the channel-info banner. Two paths:

    1. **Tune-side** — tuner calls this immediately after a
       successful tune to a STANDARD station, posting the new
       channel + network in the body so we don't race the status
       socket update. Body: ``{"channel_number": N, "network_name": "X"}``
    2. **Remote-side** — Sofabaton U2 / G20S Pro Info button calls
       with no body. We read the currently-tuned station from
       ``server_conf['status_socket']`` (the JSON file
       /player/status reads from) so the user can summon the
       banner back up after it auto-fades.

    On either path we ask master's /system/now-showing for the
    matching network's metadata and bump the banner overlay state
    with a 4s expiry. Returns ``{"ok": True}`` when a banner was
    set; ``{"ok": False, "reason": ...}`` when there's no station
    to banner (e.g. boot, no tune yet) — caller can decide whether
    to fall back to the small corner banner.
    """
    # Body is optional. Tune path passes channel + network +
    # station-config fallback fields (channel_logo, fallback title /
    # subtitle); Info-button path passes nothing and we read the
    # currently-tuned station from the status socket.
    network_name = ""
    channel_number = 0
    channel_logo = ""
    fallback_title = ""
    fallback_subtitle = ""
    network_type = ""
    try:
        body = await request.json()
        if isinstance(body, dict):
            network_name = (body.get("network_name") or "").strip()
            channel_number = int(body.get("channel_number") or 0)
            channel_logo = (body.get("channel_logo") or "").strip()
            fallback_title = (body.get("info_banner_title") or "").strip()
            fallback_subtitle = (body.get("info_banner_subtitle") or "").strip()
            network_type = (body.get("network_type") or "").strip().lower()
    except Exception:
        pass

    # TV Shows on-demand: while the tuner plays a native episode it
    # stamps content_type=tvshow + entry_uuid into the status socket —
    # Info then banners THAT episode (show / SxxEyy / title /
    # description / still) instead of the schedule lookup, which knows
    # nothing about on-demand playback. Remote-side path only: the
    # tune-side path always posts a body (and never during an episode).
    if not network_name and not channel_number:
        tv = _tvshow_info_banner_from_status()
        if tv is not None:
            return tv

    # Fall-through path (Info button): read everything from the
    # currently-tuned station's config, since no body was supplied.
    if not network_name or not channel_number:
        now: dict = {}
        try:
            sm = StationManager()
            path = sm.server_conf.get("status_socket")
            if path:
                with open(path, "r", encoding="utf-8") as fh:
                    now = json.loads(fh.read().strip()) or {}
        except (OSError, ValueError, KeyError):
            now = {}
        if not network_name:
            network_name = (now.get("network_name") or "").strip()
        if not channel_number:
            channel_number = int(now.get("channel_number") or 0)
        # Look up the station object so the Info-button path also
        # gets the channel_logo + fallback text fields.
        if network_name:
            try:
                station = StationManager().station_by_name(network_name)
                if station:
                    if not channel_logo:
                        channel_logo = (station.get("channel_logo") or "").strip()
                    if not fallback_title:
                        fallback_title = (station.get("info_banner_title") or "").strip()
                    if not fallback_subtitle:
                        fallback_subtitle = (station.get("info_banner_subtitle") or "").strip()
                    if not network_type:
                        network_type = (station.get("network_type") or "").strip().lower()
            except Exception:
                pass

    if not network_name or not channel_number:
        return {"ok": False, "reason": "no current station"}

    # Resolve channel_logo to an absolute URL for the QML Image source.
    # Stored as a master-relative path like "runtime/channel_logos/x.png";
    # the QML Image needs http://master/runtime/... so the player's
    # WebView equivalent (QtWebEngine NetworkAccessManager) can fetch.
    image_url = ""
    if channel_logo:
        try:
            sm = StationManager()
            master_url = (sm.server_conf.get("master_url") or "").strip().rstrip("/")
        except Exception:
            master_url = ""
        if not master_url:
            try:
                port = listen_port.port(StationManager().server_conf)
            except Exception:
                port = listen_port.port()
            master_url = f"http://127.0.0.1:{port}"
        # Don't double-prefix if user pasted an absolute URL.
        if channel_logo.startswith("http://") or channel_logo.startswith("https://"):
            image_url = channel_logo
        else:
            sep = "" if channel_logo.startswith("/") else "/"
            image_url = f"{master_url}{sep}{channel_logo}"

    # Standard stations try to enrich with live now-showing data.
    # Other types (loop / music / web / streaming) always render the
    # fallback fields directly.
    entry = None
    if network_type == "standard" or not network_type:
        entry = _fetch_now_showing_for_station(network_name)

    if entry:
        # Live show data wins. Image is still the station logo (per
        # design decision 2026-05-01: replace episode stills with
        # per-station logos so the banner identity stays consistent
        # across episode boundaries).
        _mark_info_banner_overlay(
            channel_number=int(channel_number),
            network_name=network_name,
            show_title=entry.get("show_title") or fallback_title or network_name,
            season_number=int(entry.get("season_number") or 0),
            episode_number=int(entry.get("episode_number") or 0),
            episode_title=entry.get("episode_title") or "",
            description=entry.get("episode_overview") or "",
            image_url=image_url,
            is_new=bool(entry.get("is_new")),
        )
    else:
        # No live data — use fallback fields. Subtitle reuses the
        # episode_title slot in the overlay state since they share
        # the same visual position; sets season+episode to 0 so the
        # QML doesn't render an "S0 E0" prefix.
        _mark_info_banner_overlay(
            channel_number=int(channel_number),
            network_name=network_name,
            show_title=fallback_title or network_name,
            season_number=0,
            episode_number=0,
            episode_title=fallback_subtitle,
            description="",
            image_url=image_url,
            is_new=False,
        )
    return {"ok": True}


# ----- Volume ------------------------------------------------------------
# A Linux box may have PulseAudio (pactl), plain ALSA (amixer) or PipeWire's
# WirePlumber (wpctl), often more than one. Every press answers the same
# shape: {"action", "method", "status", "message", "volume"}; the remotes
# show `message` and the overlay reads `volume`, which is "55%",
# "MUTED (55%)", "MUTE", "??%" or "unknown".

def _control_volume(action: str):
    """Apply one volume press ('up', 'down' or 'mute') with the first sound
    system that takes it. pactl goes first because under WSL amixer exists
    but cannot reach the sound card."""
    if sys.platform == "win32":
        return _volume_windows(action)
    have = {tool: shutil.which(tool) is not None
            for tool in ("amixer", "pactl", "wpctl")}

    # Pressing volume on a muted box should be heard: unmute first, so
    # mute then volume-up does not leave the slider moving in silence.
    if action in ("up", "down"):
        _ensure_unmuted(pactl=have["pactl"], amixer=have["amixer"],
                        wpctl=have["wpctl"])

    attempts = (("pactl", _volume_pulseaudio, "pactl failed: %s"),
                ("amixer", _volume_amixer, "amixer failed (expected in WSL): %s"),
                ("wpctl", _volume_wireplumber, "wpctl failed: %s"))
    for tool, press, failed in attempts:
        if not have[tool]:
            continue
        try:
            return press(action)
        except Exception as e:
            logger.debug(failed, e)

    raise HTTPException(
        status_code=500,
        detail="No supported audio system found or all failed. Available: "
               f"amixer={have['amixer']}, pactl={have['pactl']}, wpctl={have['wpctl']}")


def _ensure_unmuted(*, pactl: bool, amixer: bool, wpctl: bool) -> None:
    """Best-effort: set the primary sink to unmuted via whichever
    backend is available. Idempotent — unmuting an already-unmuted
    sink is a silent no-op on all three backends. Called from
    _control_volume before a volume up/down so the user's press has
    audible effect even if the sink was muted.

    Silently swallows per-backend failures because the caller is
    about to try all backends for the volume change anyway — we
    don't want an unmute failure to block the actual volume command.
    """
    if pactl:
        try:
            subprocess.run(
                ["pactl", "set-sink-mute", "@DEFAULT_SINK@", "0"],
                capture_output=True, check=False,
            )
            return
        except Exception as e:
            logger.debug("pactl unmute failed: %s", e)
    if amixer:
        # Try Master first, PCM as fallback (matches _volume_amixer).
        for mixer in ("Master", "PCM"):
            try:
                subprocess.run(
                    ["amixer", "sset", mixer, "unmute"],
                    capture_output=True, check=False,
                )
                return
            except Exception as e:
                logger.debug("amixer %s unmute failed: %s", mixer, e)
    if wpctl:
        try:
            subprocess.run(
                ["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "0"],
                capture_output=True, check=False,
            )
            return
        except Exception as e:
            logger.debug("wpctl unmute failed: %s", e)


_STEP_UP_MSG = "Volume increased by 5%"
_STEP_DOWN_MSG = "Volume decreased by 5%"
_TO_TOP_MSG = "Volume set to maximum (100%)"
_PCT_IN_BRACKETS = re.compile(r"\[(\d+)%\]")   # amixer: "Playback 45 [75%] [on]"
_PCT_PLAIN = re.compile(r"(\d+)%")              # pactl: "65536 /  100% / 0.00 dB"
_PULSE_SINK = "@DEFAULT_SINK@"
_UNKNOWN_LEVEL = "unknown"
_PIPEWIRE_SINK = "@DEFAULT_AUDIO_SINK@"


def _output_of(cmd):
    """stdout of a sound tool; a non-zero exit raises CalledProcessError."""
    return subprocess.run(cmd, capture_output=True, text=True, check=True).stdout


def _unknown_press(action):
    # A plain ValueError: _control_volume catches it like any other
    # failure and moves on to the next sound system.
    return ValueError(f"Invalid action: {action}")


def _volume_answer(action, method, message, volume, status="success"):
    return {"action": action, "method": method, "status": status,
            "message": message, "volume": volume}


def _at_the_top(action, method):
    # Volume up at 100% changes nothing and says so.
    return _volume_answer(action, method, "Volume already at maximum (100%)",
                          "100%", status="capped")


def _volume_up_step(level, to_top, by_step):
    """Volume up never goes past 100%: within one step of the top it lands
    exactly on 100%. None when already there. Returns (tool argument,
    message)."""
    if level >= 100:
        return None
    return (to_top, _TO_TOP_MSG) if level > 95 else (by_step, _STEP_UP_MSG)


def _shown_volume(percent, muted):
    return f"MUTED ({percent}%)" if muted else f"{percent}%"


def _amixer_press(mixer, action):
    """One press on one ALSA mixer control. Returns (message, volume after),
    or None when volume up is already at the top."""
    if action not in ("up", "down", "mute"):
        raise _unknown_press(action)
    # Up and mute both start from what the control says now.
    now = _output_of(["amixer", "sget", mixer]) if action != "down" else ""
    if action == "mute":
        # Read the switch ("[off]" means muted) and set the opposite.
        muted = "[off]" in now
        arg, message = ("unmute", "Mute off") if muted else ("mute", "Mute on")
    elif action == "up":
        reading = _PCT_IN_BRACKETS.search(now)
        step = _volume_up_step(int(reading.group(1)) if reading else 0,
                               "100%", "5%+")
        if step is None:
            return None
        arg, message = step
    else:
        arg, message = "5%-", _STEP_DOWN_MSG
    return message, _extract_amixer_volume(_output_of(["amixer", "sset", mixer, arg]))


def _volume_amixer(action: str):
    """ALSA. The Master control first; a card without one (or where it
    fails) is driven through PCM, and the answer then says '(PCM)'."""
    for mixer, note in (("Master", ""), ("PCM", " (PCM)")):
        try:
            done = _amixer_press(mixer, action)
        except subprocess.CalledProcessError as failed:
            if mixer == "PCM":
                raise HTTPException(status_code=500,
                                    detail=f"ALSA amixer failed: {failed.stderr}")
            continue
        if done is None:
            return _at_the_top(action, "amixer")
        message, volume = done
        return _volume_answer(action, "amixer", message + note, volume)


# Volume down and mute need no reading first; up does (see below).
_PACTL_PRESSES = {
    "down": (["set-sink-volume", _PULSE_SINK, "-5%"], _STEP_DOWN_MSG),
    "mute": (["set-sink-mute", _PULSE_SINK, "toggle"], "Mute toggled"),
}


def _volume_pulseaudio(action: str):
    """PulseAudio (and PipeWire's pulse layer) on the default sink."""
    if action in _PACTL_PRESSES:
        args, message = _PACTL_PRESSES[action]
    elif action == "up":
        level = _PCT_PLAIN.search(_get_pulseaudio_volume())
        step = _volume_up_step(int(level.group(1)) if level else 0, "100%", "+5%")
        if step is None:
            return _at_the_top(action, "pulseaudio")
        args, message = ["set-sink-volume", _PULSE_SINK, step[0]], step[1]
    else:
        raise _unknown_press(action)
    try:
        _output_of(["pactl", *args])
    except subprocess.CalledProcessError as failed:
        raise HTTPException(status_code=500,
                            detail=f"PulseAudio pactl failed: {failed.stderr}")
    after = _get_pulseaudio_mute_status() if action == "mute" else _get_pulseaudio_volume()
    return _volume_answer(action, "pulseaudio", message, after)


# wpctl caps at 100% itself (--limit=1.0), so up needs no reading first.
_WPCTL_PRESSES = {
    "up": (["set-volume", _PIPEWIRE_SINK, "0.05+", "--limit=1.0"], _STEP_UP_MSG),
    "down": (["set-volume", _PIPEWIRE_SINK, "0.05-"], _STEP_DOWN_MSG),
    "mute": (["set-mute", _PIPEWIRE_SINK, "toggle"], "Mute toggled"),
}


def _volume_wireplumber(action: str):
    """WirePlumber, on PipeWire systems without the pulse layer."""
    if action not in _WPCTL_PRESSES:
        raise _unknown_press(action)
    args, message = _WPCTL_PRESSES[action]
    try:
        _output_of(["wpctl", *args])
    except subprocess.CalledProcessError as failed:
        raise HTTPException(status_code=500,
                            detail=f"WirePlumber wpctl failed: {failed.stderr}")
    return _volume_answer(action, "wireplumber", message, _get_wireplumber_volume())


def _extract_amixer_volume(output: str) -> str:
    """The level amixer printed (first channel) and whether it is muted."""
    try:
        level = _PCT_IN_BRACKETS.search(output)
        return _shown_volume(level.group(1) if level else "??", "[off]" in output)
    except Exception:  # not text at all
        return _UNKNOWN_LEVEL


def _get_pulseaudio_volume() -> str:
    """The default sink's level, e.g. '75%' (first channel)."""
    try:
        level = _PCT_PLAIN.search(_output_of(["pactl", "get-sink-volume", _PULSE_SINK]))
    except Exception:  # pactl missing or failing
        return _UNKNOWN_LEVEL
    return f"{level.group(1)}%" if level else _UNKNOWN_LEVEL


def _get_pulseaudio_mute_status() -> str:
    """Level plus mute state after a mute toggle. pactl answers
    'Mute: yes' / 'Mute: no'. If either question fails the overlay
    just shows MUTE."""
    try:
        mute = _output_of(["pactl", "get-sink-mute", _PULSE_SINK])
        volume = _output_of(["pactl", "get-sink-volume", _PULSE_SINK])
    except Exception:  # pactl missing or failing
        return "MUTE"
    level = _PCT_PLAIN.search(volume)
    return _shown_volume(level.group(1) if level else "??", "yes" in mute.lower())


_WPCTL_READING = re.compile(r"Volume:\s+([\d.]+)")


def _get_wireplumber_volume() -> str:
    """wpctl answers 'Volume: 0.75', with ' [MUTED]' after it when muted."""
    try:
        out = _output_of(["wpctl", "get-volume", _PIPEWIRE_SINK])
        reading = _WPCTL_READING.search(out)
        if not reading:
            return _UNKNOWN_LEVEL
        return _shown_volume(round(float(reading.group(1)) * 100), "[MUTED]" in out)
    except Exception:  # wpctl missing or failing
        return _UNKNOWN_LEVEL


# ============================================================================
# MPV IPC helper — lightweight direct socket communication with the
# running MPV instance for operations that don't go through the player
# command queue (subtitles, future: audio track selection, etc.)
# ============================================================================

_MPV_SOCKET = platform_compat.mpv_ipc_path()  # matches mpv_item; named pipe on Windows


def _mpv_ipc_win(command_args: list, timeout: float = 2.0) -> dict:
    """Windows mpv IPC over the named pipe.

    AF_UNIX can't reach a Win32 named pipe, so the POSIX socket path
    below is unusable on Windows. mpv's input-ipc-server pipe is a
    byte-stream pipe that opens like a file: write one JSON command +
    newline, then read until the response line (the one with "error").
    The exchange runs on a daemon thread joined with `timeout` so a
    stalled pipe can't wedge the API worker; a brief retry covers the
    pipe being momentarily busy between one-shot commands.
    """
    out = {"resp": None, "exc": None}

    def _work():
        pipe = None
        deadline = time.time() + timeout
        try:
            while True:
                try:
                    pipe = open(_MPV_SOCKET, "r+b", buffering=0)
                    break
                except OSError:
                    if time.time() >= deadline:
                        raise
                    time.sleep(0.02)
            pipe.write((json.dumps({"command": command_args}) + "\n").encode("utf-8"))
            pipe.flush()
            buf = b""
            while True:
                chunk = pipe.read(4096)
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line.decode("utf-8"))
                    except json.JSONDecodeError:
                        continue
                    if "error" in obj:
                        out["resp"] = obj
                        return
            out["resp"] = {"error": "no response", "data": None}
        except Exception as e:  # noqa: BLE001
            out["exc"] = e
        finally:
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass

    t = threading.Thread(target=_work, daemon=True, name="Krevon-mpv-ipc-win")
    t.start()
    t.join(timeout + 0.5)
    if t.is_alive():
        raise HTTPException(status_code=504, detail="MPV did not respond in time.")
    if out["exc"] is not None:
        raise HTTPException(
            status_code=503,
            detail=f"MPV is not reachable ({out['exc']}). Is the player running?",
        )
    if out["resp"] is not None:
        return out["resp"]
    return {"error": "no response", "data": None}


def _mpv_ipc(command_args: list, timeout: float = 2.0) -> dict:
    """Send a single JSON command to the MPV IPC socket and return the
    parsed response.

    Uses a raw Unix domain socket rather than instantiating a
    python-mpv-jsonipc MPV object, because the API server process
    only needs transient one-shot commands and does not own the MPV
    lifecycle. Each call opens and closes its own connection so there
    is no shared state or stale-socket risk.

    Raises HTTPException on any failure (socket not found, timeout,
    bad JSON) so callers can just propagate it.
    """
    if platform_compat.IS_WINDOWS:
        return _mpv_ipc_win(command_args, timeout)
    try:
        sock = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect(_MPV_SOCKET)
    except (OSError, ConnectionRefusedError) as e:
        raise HTTPException(
            status_code=503,
            detail=f"MPV is not reachable ({e}). Is the player running?",
        )
    try:
        payload = json.dumps({"command": command_args}) + "\n"
        sock.sendall(payload.encode("utf-8"))
        # MPV sends back one JSON object per line. We only care about
        # the response to the command we just sent — read until we get
        # a line that has a "request_id" or "error" key (MPV always
        # includes "error" in command responses, even on success where
        # error=="success").
        buf = b""
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
            # Process complete lines
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line.decode("utf-8"))
                except json.JSONDecodeError:
                    continue
                # MPV command responses have an "error" key.
                # Event notifications have an "event" key — skip those.
                if "error" in obj:
                    return obj
        # If we got here the socket closed without a response.
        return {"error": "no response", "data": None}
    except _socket.timeout:
        raise HTTPException(
            status_code=504,
            detail="MPV did not respond in time.",
        )
    except OSError as e:
        raise HTTPException(
            status_code=503,
            detail=f"MPV communication error: {e}",
        )
    finally:
        try:
            sock.close()
        except OSError:
            pass


def _mpv_get_property(name: str):
    """Read an MPV property. Returns the value or None on error."""
    resp = _mpv_ipc(["get_property", name])
    if resp.get("error") == "success":
        return resp.get("data")
    return None


def _mpv_set_property(name: str, value):
    """Set an MPV property. Returns the response dict."""
    return _mpv_ipc(["set_property", name, value])


# ============================================================================
# Subtitle control
# ============================================================================


def _subtitle_state() -> dict:
    """Build a status dict describing the current subtitle state.

    Talks to MPV to read `sid` (the selected subtitle track ID, or
    false when no track is selected) and the count of available
    subtitle tracks in the current file.
    """
    sid = _mpv_get_property("sid")
    # sid is False / "no" when no track is selected, or an int when
    # a track is active.
    is_on = sid is not None and sid is not False and sid != "no"

    # Count available subtitle tracks so the UI can hide the CC button
    # entirely on files that have zero subtitle tracks.
    sub_count = 0
    try:
        track_list = _mpv_get_property("track-list") or []
        sub_count = sum(1 for t in track_list if t.get("type") == "sub")
    except Exception:
        pass

    # Get the label of the active track if one is selected.
    track_label = None
    if is_on:
        try:
            for t in (_mpv_get_property("track-list") or []):
                if t.get("type") == "sub" and t.get("selected"):
                    track_label = t.get("lang") or t.get("title") or f"Track {t.get('id')}"
                    break
        except Exception:
            pass

    return {
        "subtitles": "on" if is_on else "off",
        "track_id": sid if is_on else None,
        "track_label": track_label,
        "available_tracks": sub_count,
    }


@router.get("/subtitles/status")
def subtitles_status():
    """Return the current subtitle state without changing anything.

    Useful for the remote UI and iOS app to render the CC button in
    the correct initial state on page load.
    """
    return _subtitle_state()


def _set_sticky_subs(on: bool) -> None:
    """Mirror the user's CC-toggle into the in-process sticky-subs flag.

    On the Qt player, mpv re-applies sid=no on every loadfile (per the
    init defaults), which silently undid CC every clip transition.
    krevon.qt.mpv_item now registers a file-loaded callback that re-
    asserts sid when this flag is True. Master/standalone don't run the
    Qt player at all, so the import is lazy + best-effort.
    """
    try:
        from krevon.qt import mpv_item as _mpv_item
        _mpv_item.set_sticky_subs(on)
    except Exception:
        # Not running in the Qt player process — fine; nothing to mirror.
        pass


def _first_subtitle_track_id():
    """Return the integer id of the first subtitle track in mpv's
    track-list, or None if the file has no sub tracks. Used by
    toggle-on so we set sid to a real track instead of relying on
    mpv's `auto` heuristic — which doesn't reliably pick sidecars
    added via sub-add (no default flag, no --slang match)."""
    try:
        for t in (_mpv_get_property("track-list") or []):
            if t.get("type") == "sub":
                tid = t.get("id")
                return int(tid) if tid is not None else None
    except Exception:
        pass
    return None


def _ordered_sub_tracks():
    """Subtitle tracks in mpv track-list order: list of
    {id, lang, title, selected}. Empty when the file has no subs."""
    out = []
    try:
        for t in (_mpv_get_property("track-list") or []):
            if t.get("type") == "sub":
                out.append({
                    "id": t.get("id"),
                    "lang": (t.get("lang") or ""),
                    "title": (t.get("title") or ""),
                    "selected": bool(t.get("selected")),
                })
    except Exception:
        pass
    return out


@router.get("/subtitles/cycle")
@router.post("/subtitles/cycle")
@router.get("/subtitles/toggle")
@router.post("/subtitles/toggle")
def subtitles_toggle(request: Request):
    """CYCLE subtitles: off → track 1 → track 2 → … → off.

    The remote's subtitle button (and the web/iOS CC control) call
    this. With one track it behaves like the old on/off toggle; with
    several it steps through each, then off. The landed track's
    LANGUAGE is remembered (sticky) so the choice carries across clip
    transitions within the channel; channel change resets it. Marks
    the channel 'user-touched' so the per-show auto-on default doesn't
    re-enable subs after the viewer turned them off.
    """
    tracks = _ordered_sub_tracks()
    if not tracks:
        # No subtitle tracks — nothing to cycle. Report off.
        logger.info("[subtitles] cycle with no tracks available — no-op")
        state = _subtitle_state()
        _mark_subtitles_overlay(on=False, track_label=None)
        return state

    # Current position: index of the selected track, or -1 = off.
    cur = next((i for i, t in enumerate(tracks) if t["selected"]), -1)
    # Cycle order: track0, track1, …, track(n-1), OFF, (wrap to track0).
    # next index: cur+1; when it passes the last track → off (-1).
    nxt = cur + 1
    if nxt >= len(tracks):
        nxt = -1  # off

    try:
        from krevon.qt import mpv_item as _mpv_item
        _mpv_item.mark_sub_user_touched()
    except Exception:
        _mpv_item = None

    if nxt == -1:
        _mpv_set_property("sid", False)
        _set_sticky_subs(False)
    else:
        tid = tracks[nxt]["id"]
        _mpv_set_property("sid", tid)
        _set_sticky_subs(True)
        if _mpv_item is not None:
            try:
                _mpv_item.set_sticky_sub_lang(tracks[nxt]["lang"] or None)
            except Exception:
                pass

    state = _subtitle_state()
    _mark_subtitles_overlay(
        on=(state.get("subtitles") == "on"),
        track_label=state.get("track_label"),
    )
    return state


# ============================================================================
# PPV "back" button — returns to the PPV channel from a playing movie.
# As of 2026-05-01 the PPV browse channel is hardwired to ch 3 by
# ppv_bootstrap (mirrors Guide @ ch 1 + Games @ ch 4). The endpoint
# stays so existing remote/web callers don't break, but the resolution
# is now a constant instead of a per-station-discovery scan.
# ============================================================================


def _resolve_ppv_back_channel() -> int:
    """Hardwired PPV browse channel."""
    from krevon import ppv_bootstrap
    return ppv_bootstrap.PPV_CHANNEL


@router.post("/ppv/back")
def ppv_back():
    """The remote's BACK during a movie: return to the PPV browse channel
    without the remote having to know its number. Unlike Stop's PPV case
    it does not touch the last-channel history."""
    channel = _resolve_ppv_back_channel()
    _write_channel_command({"command": "direct", "channel": channel})
    return {"channel": channel}


# ============================================================================
# Playback transport controls (pause / seek) — used by the web remote
# only during PPV movie playback. The endpoints themselves are always
# callable; the remote UI handles the "only when PPV" gating by reading
# content_type from /player/status.
# ============================================================================


@router.post("/playback/toggle")
def playback_toggle(request: Request):
    """Toggle MPV between paused and playing.

    PPV-only: scheduled TV channels don't have meaningful pause
    semantics (the schedule keeps advancing real-time even if the
    user pauses, so unpausing puts them somewhere they didn't
    expect). Reject with ok=false when no PPV movie is active so
    the U2's play/pause button + web remote stay inert during
    regular TV.
    """
    # Music channel: on-demand, real pause semantics (no schedule
    # advancing underneath) — let the remote's Play/Pause work.
    if _is_music_channel():
        resp = _mpv_ipc(["cycle", "pause"])
        ok = resp.get("error") == "success"
        return {"ok": ok, "paused": bool(_mpv_get_property("pause")),
                "context": "music"}
    if not (_is_playing_ppv() or _is_playing_tvshow()):
        # Nothing to pause: a web channel's page gets the key instead (PPV's
        # Play opens its search, 2026-12-06; on a regular channel there is
        # no page and the tuner drops it).
        command_queue = getattr(request.app.state, "player_command_queue", None)
        if command_queue is not None:
            command_queue.put({"command": "web_key", "key": "p"})
        return {"ok": False, "reason": "not_in_ppv", "paused": False}
    resp = _mpv_ipc(["cycle", "pause"])
    ok = resp.get("error") == "success"
    paused = _mpv_get_property("pause")
    if ok:
        _mark_transport_overlay()
    return {"ok": ok, "paused": bool(paused)}


@router.post("/playback/seek/{seconds}")
def playback_seek(seconds: int, request: Request):
    """Seek MPV by N seconds relative to the current position.
    Positive jumps forward, negative jumps back.

    PPV-only: TV channels are scheduled real-time playback — a
    seek would desync from the schedule (user thinks they're
    rewinding, but the next block boundary still hits at the
    wall-clock moment, which feels broken). Reject during regular
    TV so the U2's FF/RW and the web remote's prev/next stay
    inert outside PPV movies.

    Double-tap upgrade: two same-direction seeks of magnitude > 10s
    within DOUBLE_TAP_WINDOW are upgraded to a 30s jump (vs the
    base 15s). Hold-to-scrub ticks (typically ±10s at 200ms cadence)
    flow through unchanged thanks to the strict `> 10` threshold.
    Mirrors
    PlayerState.recordSeekAndCheckDoubleTap on the Mac player.
    """
    # Music channel: FF/RW = skip track (not scrub). The bridge
    # sends +N for forward, -N for rewind; sign picks next/prev.
    if _is_music_channel():
        cmd = ["playlist-next", "weak"] if seconds >= 0 else ["playlist-prev", "weak"]
        resp = _mpv_ipc(cmd)
        return {"ok": resp.get("error") == "success",
                "skipped": "next" if seconds >= 0 else "prev",
                "context": "music"}
    if not (_is_playing_ppv() or _is_playing_tvshow()):
        return {"ok": False, "reason": "not_in_ppv", "seconds": 0, "display_hint": 0}
    extra, display_hint = _record_seek_check_double_tap(seconds)
    actual = seconds + extra
    resp = _mpv_ipc(["seek", actual, "relative"])
    ok = resp.get("error") == "success"
    if ok:
        _mark_transport_overlay(seek_hint=display_hint)
    return {"ok": ok, "seconds": actual, "display_hint": display_hint}


# ============================================================================
# On-demand music channel — transport
#
# The music channel is a `web` station: the WebView shows the browse /
# now-playing UI while mpv plays the audio underneath (audio-only, so
# nothing competes for the screen — the WebView is always the visible
# layer). The page drives mpv DIRECTLY through these same-origin
# endpoints via the existing one-shot mpv IPC layer — no command-queue
# round-trip (mirrors how /player/subtitles and /player/playback work).
# Tune-away (channel change) stops mpv so audio doesn't bleed into the
# next channel (handled in tuner.py for the music web station).
# ============================================================================

def _resolve_track(path: str):
    """Library realpath (master-container shape) → a thing mpv can
    open: a local file path OR an http(s) master-stream URL, exactly
    like the PPV path. mpv already has the X-Krevon-Media-Auth header
    wired globally for master-direct streaming."""
    from krevon import media_path
    return media_path.resolve_library_path(path)


# All /player/music/* control endpoints mutate ONE mpv instance +
# these module globals. FastAPI runs on a single loop but endpoints
# run in a threadpool (sync defs) and music_play is a multi-step
# stop/clear/loadfile* sequence — a concurrent /shuffle or a
# double-pressed Play could interleave and desync globals vs mpv.
# Serialize every music-control critical section with this lock.
_music_lock = threading.Lock()
# Shuffle is a mpv playlist mutation (playlist-shuffle), not a
# queryable boolean — track desired state. One player == one mpv ==
# one session, so a module global is sufficient (reset on new queue).
_music_shuffle = False
# mpv playlist entry-id → ORIGINAL submit index. mpv's playlist-pos
# indexes the CURRENT (possibly shuffled) playlist, but the UI's
# queue[] is in submit order. Entry `id` is unique + stable across
# shuffle AND across duplicate URLs (same track twice in a queue),
# so this maps the now-playing entry back to its original slot
# unambiguously. Without it, shuffling/dupes show the wrong song.
_music_ids: dict = {}


def _require_music():
    """Music transport only makes sense on a box with mpv. Mirrors
    music_play's guard so master returns a clean 403 instead of
    failing noisily down in the mpv IPC layer."""
    from krevon.server.api.role_guard import require_local_player
    require_local_player()


def _snapshot_music_ids():
    """Capture {mpv entry id: original index} from the freshly-built
    playlist (called right after load, before any shuffle, so mpv
    order == submit order)."""
    pl = _mpv_get_property("playlist")
    out = {}
    if isinstance(pl, list):
        for idx, entry in enumerate(pl):
            eid = entry.get("id") if isinstance(entry, dict) else None
            if eid is not None:
                out[eid] = idx
    return out


@router.post("/music/play")
async def music_play(request: Request):
    """Replace the mpv playlist with an ordered list of tracks and
    start at `start_index`. Body: {tracks:[{path,...}], start_index}.
    `path` is the library realpath the music browse API returns."""
    _require_music()
    body = await request.json()
    tracks = body.get("tracks") or []
    start_index = int(body.get("start_index") or 0)
    if not tracks:
        raise HTTPException(status_code=400, detail="tracks is required")
    urls = []
    for t in tracks:
        p = (t or {}).get("path")
        if p:
            urls.append(_resolve_track(p))
    if not urls:
        raise HTTPException(status_code=400, detail="no resolvable tracks")
    start_index = max(0, min(start_index, len(urls) - 1))
    global _music_shuffle, _music_ids
    with _music_lock:
        _music_shuffle = False  # fresh queue = original order
        _mpv_ipc(["stop"])
        _mpv_ipc(["playlist-clear"])
        for u in urls:
            _mpv_ipc(["loadfile", u, "append"])
        _mpv_set_property("playlist-pos", start_index)
        _mpv_set_property("pause", False)
        _music_ids = _snapshot_music_ids()
    return {"ok": True, "count": len(urls), "start_index": start_index}


@router.post("/music/pause")
def music_pause():
    """Toggle pause. On-demand music has real pause semantics (no
    schedule advancing underneath, unlike scheduled TV)."""
    _require_music()
    with _music_lock:
        resp = _mpv_ipc(["cycle", "pause"])
        return {"ok": resp.get("error") == "success",
                "paused": bool(_mpv_get_property("pause"))}


@router.post("/music/next")
def music_next():
    _require_music()
    with _music_lock:
        resp = _mpv_ipc(["playlist-next", "weak"])
        return {"ok": resp.get("error") == "success",
                "pos": _music_orig_pos()}


@router.post("/music/prev")
def music_prev():
    _require_music()
    with _music_lock:
        resp = _mpv_ipc(["playlist-prev", "weak"])
        return {"ok": resp.get("error") == "success",
                "pos": _music_orig_pos()}


@router.post("/music/seek/{position}")
def music_seek(position: int):
    """Seek to an ABSOLUTE position (seconds) in the current track —
    the scrubber on the now-playing screen sends an absolute target."""
    _require_music()
    with _music_lock:
        resp = _mpv_ipc(["seek", max(0, position), "absolute"])
    return {"ok": resp.get("error") == "success", "position": max(0, position)}


def _music_orig_pos():
    """The now-playing track's index in the ORIGINAL submitted order
    (shuffle- AND duplicate-safe via mpv entry id). Falls back to
    mpv playlist-pos. Caller already holds _music_lock (or it's the
    ~1/s status read, where a transient stale value is harmless)."""
    pos = _mpv_get_property("playlist-pos")
    pl = _mpv_get_property("playlist")
    if isinstance(pl, list) and _music_ids:
        cur = None
        for i, entry in enumerate(pl):
            if not isinstance(entry, dict):
                continue
            if entry.get("current") or entry.get("playing") or i == pos:
                cur = entry.get("id")
                if entry.get("current"):
                    break
        if cur is not None and cur in _music_ids:
            return _music_ids[cur]
    return pos


def _repeat_mode() -> str:
    """Derive the repeat mode from mpv's loop properties.
    loop-file=inf → 'one'; loop-playlist=inf → 'all'; else 'off'."""
    lf = _mpv_get_property("loop-file")
    if lf in ("inf", True) or (isinstance(lf, int) and lf):
        return "one"
    lp = _mpv_get_property("loop-playlist")
    if lp in ("inf", True) or (isinstance(lp, int) and lp):
        return "all"
    return "off"


@router.post("/music/shuffle")
async def music_shuffle(request: Request):
    """Toggle shuffle. Body {on: bool}. Shuffling keeps the currently
    playing track and reorders the rest; un-shuffle restores the
    original order (mpv playlist-unshuffle)."""
    _require_music()
    global _music_shuffle
    body = await request.json()
    on = bool(body.get("on"))
    with _music_lock:
        _mpv_ipc(["playlist-shuffle"] if on else ["playlist-unshuffle"])
        _music_shuffle = on
        return {"ok": True, "shuffle": _music_shuffle,
                "pos": _music_orig_pos()}


@router.post("/music/repeat")
async def music_repeat(request: Request):
    """Set repeat mode. Body {mode: 'off'|'all'|'one'}."""
    _require_music()
    body = await request.json()
    mode = (body.get("mode") or "off").lower()
    if mode not in ("off", "all", "one"):
        raise HTTPException(status_code=400, detail="bad repeat mode")
    with _music_lock:
        if mode == "one":
            _mpv_set_property("loop-file", "inf")
            _mpv_set_property("loop-playlist", "no")
        elif mode == "all":
            _mpv_set_property("loop-file", "no")
            _mpv_set_property("loop-playlist", "inf")
        else:
            _mpv_set_property("loop-file", "no")
            _mpv_set_property("loop-playlist", "no")
    return {"ok": True, "repeat": mode}


@router.get("/music/status")
def music_status():
    """Now-playing snapshot for the UI to poll (~1/s): playlist
    position, elapsed/duration, paused, mpv's media title. The page
    maps `pos` back onto the track list it already has for rich
    artist/album/art display."""
    _require_music()
    with _music_lock:
        return {
            "ok": True,
            "pos": _music_orig_pos(),
            "count": _mpv_get_property("playlist-count"),
            "time": _mpv_get_property("time-pos") or 0,
            "duration": _mpv_get_property("duration") or 0,
            "paused": bool(_mpv_get_property("pause")),
            "title": _mpv_get_property("media-title"),
            "idle": bool(_mpv_get_property("idle-active")),
            "shuffle": _music_shuffle,
            "repeat": _repeat_mode(),
        }


# -----------------------------------------------------------------------------
# Rental artifact cleanup (Phase 3 — Master-Direct Media Streaming, Linux)
#
# Master fans out DELETE /player/emulator/rental-artifacts?library_path=<…>
# to every player that ever served a given rental, when the rental is
# checked back in. Each player wipes its own cached + emulator state so
# nothing piles up on the box.
#
# What gets wiped on Linux:
#   1. Fetched ROM cache file at ~/.cache/krevon/libretro/fetched/<sha>.<ext>
#      (only present in HTTP / master-direct mode)
#   2. RetroArch auto-save state + SRAM for the ROM basename, in both
#      ~/.config/retroarch/{states,saves}/ and the Flatpak path under
#      ~/.var/app/org.libretro.RetroArch/config/retroarch/{states,saves}/
#
# Best-effort: any individual cleanup failure is logged + skipped; we
# return what we wiped so the master can record it. Returns 200 even
# on partial cleanup — the master treats absence (404) vs partial as
# the only meaningful distinction.
# -----------------------------------------------------------------------------

@router.delete("/emulator/rental-artifacts")
def delete_rental_artifacts(library_path: str = ""):
    """Wipe locally-cached ROM + RetroArch save state for a rental.

    `library_path` is the master-side canonical path (e.g.
    ``media/games/nes/Foo.zip``). We use its basename to match
    RetroArch save files, and recompute the HTTP URL for the
    fetched-cache lookup.
    """
    import os as _os
    import logging as _logging
    log = _logging.getLogger("Krevon.rental_cleanup")

    summary = {
        "library_path": library_path,
        "fetched": [],
        "savestates": [],
        "saves": [],
        "errors": [],
    }

    if not library_path:
        return summary

    basename = library_path.rsplit("/", 1)[-1]
    stem = basename
    if "." in stem:
        stem = stem.rsplit(".", 1)[0]

    # 1. Fetched ROM cache. Recompute the URL the player would have
    # built and clear that key. master_url is set on every player;
    # absent only on standalone/master rigs which don't fetch ROMs.
    try:
        from krevon.station_manager import StationManager as _SM
        conf = _SM().server_conf or {}
        master_url = (conf.get("master_url") or "").rstrip("/")
        if master_url:
            # Mirror media_path._http_mode_resolve URL construction
            from urllib.parse import quote
            segments = [quote(s, safe="") for s in library_path.split("/") if s]
            url = f"{master_url}/media/stream/" + "/".join(segments)
            from krevon.libretro_rom_fetch import clear_for_url, _sha1_of_url, _ext_from_url, cache_dir
            # Try to find the file before deleting so we can report.
            key = _sha1_of_url(url)
            ext = _ext_from_url(url)
            target = _os.path.join(cache_dir(), key + ext)
            exists = _os.path.isfile(target)
            if clear_for_url(url) and exists:
                summary["fetched"].append(target)
    except Exception as e:
        log.warning("rental cleanup: fetched-cache wipe failed: %s", e)
        summary["errors"].append(f"fetched: {e}")

    # 2. RetroArch save state + SRAM by basename. Look in the standard
    # config dir and the Flatpak install path. RetroArch names files as
    # `<rom-stem>.state` and `<rom-stem>.srm` (and `.state.auto` for the
    # auto-save). Match prefix to also catch numbered slots
    # (`<rom-stem>.state1`, `<rom-stem>.state2`, …).
    retroarch_roots = [
        _os.path.expanduser("~/.config/retroarch"),
        _os.path.expanduser("~/.var/app/org.libretro.RetroArch/config/retroarch"),
    ]
    for root in retroarch_roots:
        for sub, key in (("states", "savestates"), ("saves", "saves")):
            d = _os.path.join(root, sub)
            if not _os.path.isdir(d):
                continue
            try:
                for name in _os.listdir(d):
                    # Match the ROM stem against either `stem.*` or
                    # exact `basename` (RetroArch sometimes writes by
                    # full filename rather than stem when the user has
                    # the option set).
                    if name.startswith(stem + ".") or name == basename:
                        full = _os.path.join(d, name)
                        try:
                            _os.remove(full)
                            summary[key].append(full)
                        except OSError as oe:
                            log.warning("rental cleanup: failed to remove %s: %s", full, oe)
                            summary["errors"].append(f"{key}: {oe}")
            except OSError as oe:
                log.warning("rental cleanup: failed to list %s: %s", d, oe)
                summary["errors"].append(f"list {d}: {oe}")

    log.info(
        "rental cleanup for %s: fetched=%d states=%d saves=%d errors=%d",
        library_path,
        len(summary["fetched"]),
        len(summary["savestates"]),
        len(summary["saves"]),
        len(summary["errors"]),
    )
    return summary


# =============================================================================
# Save state browser — /player/emulator/savestates and /savestate/{key}
#
# Linux port of the Mac player's bulk save-state management. Files
# live at ``~/.local/share/krevon/libretro/states/<sha1>.state`` (see
# krevon/libretro_core.py STATE_DIR). The /static/controllers.html
# admin page lists them by SHA1 key with bytes + mtime, lets the
# user delete individual entries.
# =============================================================================

import datetime as _dt
import os as _os


def _state_dir() -> str:
    return _os.path.expanduser("~/.local/share/krevon/libretro/states")


@router.get("/emulator/savestates")
def list_savestates():
    """List every save state file on disk (descending by mtime).
    Returns ``[{key, bytes, mtimeISO8601}]`` — wire format mirrors
    Mac's SaveStateSummary so the same admin page works on both
    players."""
    d = _state_dir()
    if not _os.path.isdir(d):
        return []
    out = []
    try:
        names = _os.listdir(d)
    except OSError:
        return []
    for name in names:
        if not name.endswith(".state"):
            continue
        full = _os.path.join(d, name)
        try:
            st = _os.stat(full)
        except OSError:
            continue
        out.append({
            "key": name[: -len(".state")],
            "bytes": int(st.st_size),
            "mtimeISO8601": _dt.datetime.fromtimestamp(
                st.st_mtime, tz=_dt.timezone.utc
            ).isoformat(),
        })
    out.sort(key=lambda e: e["mtimeISO8601"], reverse=True)
    return out


@router.delete("/emulator/savestate/{key}")
def delete_savestate(key: str):
    """Delete a specific save-state file by its SHA1 key. Validates
    that the key is hex-only to prevent path traversal."""
    if not key or not all(c in "0123456789abcdefABCDEF" for c in key):
        raise HTTPException(status_code=400,
                            detail="key must be hex (no path traversal)")
    target = _os.path.join(_state_dir(), key + ".state")
    if not _os.path.isfile(target):
        return {"ok": False}
    try:
        _os.remove(target)
        return {"ok": True}
    except OSError as e:
        logger.warning("delete_savestate(%s) failed: %s", key, e)
        return {"ok": False}


# =============================================================================
# Controller calibration — /player/emulator/controllers/*
#
# Linux port of the Mac player's calibration HTTP surface (see
# project_controller_calibration.md + Mac LibretroInput.swift).
#
# IPC architecture: this API server runs in a SEPARATE process from
# the Qt player. The player owns the only SDL2 instance (we tried two
# parallel SDL instances on the same evdev device — events get
# delivered to whichever opened first, the other's GetButton always
# returns 0, AND the wizard's "suppress nav presses" flag wouldn't
# reach the player's bridge). So:
#
#   * GET endpoints read /tmp/krevon-input-state.json that the player
#     publishes on every state change.
#   * POST/PUT/DELETE endpoints push command dicts onto the
#     multiprocessing.Queue at app.state.input_cmd_queue — player
#     drains it on every input pump tick (~250Hz, sub-ms latency).
#
# Profile persistence (controllers.json) lives on disk in the player
# process; the API process never touches that file.
# =============================================================================


_STATE_PATH = platform_compat.temp_path("krevon-input-state.json")  # matches libretro_input.STATE_PATH


def _read_state_file() -> dict:
    """Read the player-published input state. Tolerant of the file
    not existing yet (player not started / SDL not ready)."""
    try:
        with open(_STATE_PATH, "r", encoding="utf-8") as fp:
            data = json.load(fp)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _send_input_cmd(request: Request, cmd: dict) -> bool:
    """Push a command dict onto the player's input command queue."""
    q = getattr(request.app.state, "input_cmd_queue", None)
    if q is None:
        return False
    try:
        q.put_nowait(cmd)
        return True
    except Exception as e:
        logger.warning("input cmd %r enqueue failed: %s", cmd, e)
        return False


@router.get("/emulator/controllers")
def list_controllers():
    """List currently attached gamepads + their effective profile."""
    return _read_state_file().get("controllers", [])


@router.post("/emulator/controllers/{port}/calibrate")
async def post_controller_calibrate(port: int, request: Request):
    """Enter / leave wizard mode for a port. Body: {active: bool}."""
    if port < 1 or port > 4:
        raise HTTPException(status_code=400, detail="port must be 1..4")
    body = await request.json()
    active = bool(body.get("active", False))
    ok = _send_input_cmd(request, {
        "op": "set_calibration", "port": port, "active": active,
    })
    return {"ok": ok}


@router.get("/emulator/controllers/{port}/last-press")
def get_controller_last_press(port: int):
    """Wizard polls this 4× per second during a 'press the X button'
    step. Returns {usage, ageMs} (both null = no press captured yet).
    On Linux, 'usage' is the SDL joystick raw button index —
    semantically equivalent to Mac's HID usage as a stable
    per-pad token."""
    if port < 1 or port > 4:
        raise HTTPException(status_code=400, detail="port must be 1..4")
    state = _read_state_file()
    cap = (state.get("last_press") or {}).get(str(port))
    if not cap:
        return {"usage": None, "direction": None, "ageMs": None}
    captured_at = float(cap.get("captured_at") or 0.0)
    age_ms = max(0, int((time.time() - captured_at) * 1000))
    return {
        "usage": cap.get("usage"),
        "direction": cap.get("direction"),
        "ageMs": age_ms,
    }


@router.post("/emulator/controllers/{port}/consume")
def post_controller_consume(port: int, request: Request):
    """Wizard calls this after accepting a press so the next poll
    waits for the next button."""
    if port < 1 or port > 4:
        raise HTTPException(status_code=400, detail="port must be 1..4")
    ok = _send_input_cmd(request, {"op": "consume_capture", "port": port})
    return {"ok": ok}


@router.put("/emulator/controllers/{port}/mapping")
async def put_controller_mapping(port: int, request: Request):
    """Persist a wizard-produced mapping. Body: {mapping: {NAME: int}}.
    Effective immediately + saved to controllers.json so it survives
    restart."""
    if port < 1 or port > 4:
        raise HTTPException(status_code=400, detail="port must be 1..4")
    body = await request.json()
    mapping = body.get("mapping") or {}
    if not isinstance(mapping, dict):
        raise HTTPException(status_code=400,
                            detail="mapping must be an object")
    ok = _send_input_cmd(request, {
        "op": "save_mapping", "port": port, "mapping": mapping,
    })
    return {"ok": ok}


@router.delete("/emulator/controllers/{port}/mapping")
def delete_controller_mapping(port: int, request: Request):
    """Wipe the saved profile. Reverts to defaults next pump tick."""
    if port < 1 or port > 4:
        raise HTTPException(status_code=400, detail="port must be 1..4")
    ok = _send_input_cmd(request, {"op": "delete_mapping", "port": port})
    return {"ok": ok}


@router.post("/emulator/controllers/{port}/preferred-port")
async def post_controller_preferred_port(port: int, request: Request):
    """Persist a port preference. Body: {desiredPort: 1..4}.
    Effective on next replug or restart."""
    if port < 1 or port > 4:
        raise HTTPException(status_code=400, detail="port must be 1..4")
    body = await request.json()
    desired = int(body.get("desiredPort") or 0)
    if desired < 1 or desired > 4:
        raise HTTPException(status_code=400,
                            detail="desiredPort must be 1..4")
    ok = _send_input_cmd(request, {
        "op": "set_preferred_port",
        "current_port": port,
        "desired_port": desired,
    })
    return {"ok": ok}
