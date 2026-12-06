"""HTTP surface for the master-side per-channel HLS broadcaster.

Endpoints
---------
* ``GET /livetv/channel/{N}/stream.m3u8`` — HLS manifest for ch N.
  First fetch spawns the broadcaster (or 503s if at concurrency cap).
  Subsequent fetches refresh the viewer-alive timestamp.
* ``GET /livetv/channel/{N}/{segment}.ts`` — HLS media segment.
  Also refreshes viewer-alive (so a paused-but-still-loaded player
  keeps the broadcaster from being idle-reaped).
* ``GET /livetv/channels`` — list channels available for live
  broadcast (drives the picker UI in livetv.html).
* ``GET /livetv/status`` — diagnostic view of which broadcasters are
  active + their idle counters. Admin tool.

Why not StaticFiles for HLS?
----------------------------
We need to mark viewers alive on every fetch, which means a real
route handler. StaticFiles wouldn't let us hook the read. The cost
is one Python frame per segment fetch — trivial vs the encoder
cost it's keeping alive.
"""

from __future__ import annotations

import logging
import os
from typing import Optional

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse

from krevon.livetv_broadcaster import BroadcasterRegistry
from krevon.server.api._master_proxy import proxy_get_to_master_if_player
from krevon.server.api.role_guard import is_player

_log = logging.getLogger("Krevon.livetv_api")

router = APIRouter(prefix="/livetv", tags=["livetv"])


def _master_url() -> Optional[str]:
    """Look up master_url from the player's main_config.json (set by
    the first-run wizard). Returns None on master/standalone or if
    not configured."""
    try:
        from krevon.station_manager import StationManager
        return (StationManager().server_conf or {}).get("master_url")
    except Exception:
        return None


def _redirect_hls_to_master(request: Request) -> Optional[RedirectResponse]:
    """For HLS endpoints (manifest + segments) on a player, redirect
    the browser to master's URL instead of proxying. HLS is bandwidth-
    heavy + chatty (manifest every 2s, segments at the bitrate); we
    don't want to tax the player's CPU + uplink as a middleman.

    Returns a 302 RedirectResponse on player boxes, None on master/
    standalone (caller proceeds with local handling)."""
    if not is_player():
        return None
    base = _master_url()
    if not base:
        # Player without a master configured. Local handling will
        # 404/503; better the user sees the underlying error than a
        # silent redirect to nowhere.
        return None
    target = f"{base.rstrip('/')}{request.url.path}"
    if request.url.query:
        target = f"{target}?{request.url.query}"
    return RedirectResponse(url=target, status_code=302)

# Where the broadcaster writes per-channel segments. Mirrors
# _BROADCAST_ROOT in livetv_broadcaster.py — kept module-private
# there so this is the one place callers reach into the dir layout.
_BROADCAST_ROOT = "runtime/livetv"


# ---------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------


def _channel_dir(channel_number: int) -> str:
    return os.path.join(_BROADCAST_ROOT, f"ch_{channel_number}")


def _variant_dir(channel_number: int, variant_label: str = "primary") -> str:
    """Per-variant subdir under a channel's broadcast dir.

    The broadcaster nests its segments + manifest one level deep
    (``ch_N/<variant>/...``) so multi-aspect channels can run two
    variants side by side without colliding. Single-aspect channels
    (the historical default) use ``variant_label="primary"``. The
    master-playlist composer (when it ships) writes to a separate
    ``master/`` sibling that this helper can also be pointed at.
    """
    return os.path.join(_channel_dir(channel_number), variant_label)


def _safe_segment_name(name: str) -> bool:
    """Accept only segNNNNN.ts / stream.m3u8 / similar — never a path
    traversal. Keeps the channel dir tight."""
    if "/" in name or "\\" in name or ".." in name:
        return False
    if not name.endswith(".ts") and not name.endswith(".m3u8"):
        return False
    return True


# ---------------------------------------------------------------------
# Manifest endpoint — spawn-on-demand entry point
# ---------------------------------------------------------------------


@router.get("/channel/{channel_number}/stream.m3u8")
def channel_manifest(channel_number: int, request: Request):
    """First fetch on this URL spawns the broadcaster. Subsequent
    fetches just refresh the viewer-alive timestamp + serve the
    current manifest from disk.

    Returns 503 with a clear `detail` when:
      * livetv is disabled by config
      * the channel doesn't exist
      * we're at the concurrency cap
      * the broadcaster failed to start (most commonly: ffmpeg
        couldn't open the schedule's media files)
    """
    redirect = _redirect_hls_to_master(request)
    if redirect is not None:
        return redirect
    registry = BroadcasterRegistry.shared()
    broadcaster = registry.get_or_start(channel_number)
    if broadcaster is None:
        # Distinguish the cap-hit case from genuine config issues so
        # the UI can show "try again in a minute" vs "channel
        # doesn't exist."
        from krevon.station_manager import StationManager
        try:
            station = StationManager().station_by_channel(channel_number)
        except Exception:
            station = None
        if station is None:
            raise HTTPException(
                status_code=404,
                detail=f"Channel {channel_number} not found.",
            )
        try:
            conf = StationManager().server_conf or {}
        except Exception:
            conf = {}
        if not bool(conf.get("livetv_enabled", True)):
            raise HTTPException(
                status_code=503,
                detail="Live TV is disabled on this server.",
            )
        raise HTTPException(
            status_code=503,
            detail=(
                "Server is at the live-stream concurrency cap "
                "(livetv_max_concurrent_channels). Stop watching "
                "another channel or raise the cap and retry."
            ),
        )

    # Single-aspect channels write to ch_N/primary/. The master-
    # playlist composer (when it ships for multi-aspect channels)
    # will land at ch_N/master/stream.m3u8 and this lookup will
    # prefer it when present, falling back to primary.
    master_path = os.path.join(_variant_dir(channel_number, "master"),
                               "stream.m3u8")
    primary_path = os.path.join(_variant_dir(channel_number, "primary"),
                                "stream.m3u8")
    manifest_path = master_path if os.path.isfile(master_path) else primary_path
    # Read in one go (see channel_segment): a restart can remove the
    # file between a check and FileResponse opening it.
    try:
        with open(manifest_path, "rb") as fh:
            body = fh.read()
    except (FileNotFoundError, IsADirectoryError):
        # Broadcaster started but ffmpeg hasn't finished writing the
        # first manifest yet. Tell the client to retry.
        raise HTTPException(
            status_code=503,
            detail="Stream is starting up — retry in a moment.",
        )
    # Mark alive even if get_or_start already did — manifest fetches
    # from a live player happen ~once per HLS_TIME (2s) and are the
    # primary source of liveness signal.
    registry.mark_viewer_alive(channel_number)
    return Response(
        content=body,
        media_type="application/vnd.apple.mpegurl",
        headers={"Cache-Control": "no-cache"},
    )


# ---------------------------------------------------------------------
# Segment endpoint — viewer-alive refresh + file serve
# ---------------------------------------------------------------------


@router.get("/channel/{channel_number}/{segment:path}")
def channel_segment(channel_number: int, segment: str, request: Request):
    redirect = _redirect_hls_to_master(request)
    if redirect is not None:
        return redirect
    # Composed master playlist references segments with a variant
    # prefix ("16x9/seg00100.ts"). Single-variant playlists use a
    # bare filename ("seg00100.ts"). Accept either, reject anything
    # with traversal characters or more than one slash.
    if ".." in segment or "\\" in segment:
        raise HTTPException(status_code=400, detail="Invalid segment name.")
    parts = segment.split("/")
    if len(parts) > 2 or any(not p for p in parts):
        raise HTTPException(status_code=400, detail="Invalid segment name.")
    if len(parts) == 2:
        v, fname = parts
        if not v.replace("_", "").replace("x", "").isalnum():
            raise HTTPException(status_code=400, detail="Invalid variant.")
        if not _safe_segment_name(fname):
            raise HTTPException(status_code=400, detail="Invalid segment name.")
        path = os.path.join(_variant_dir(channel_number, v), fname)
    else:
        if not _safe_segment_name(segment):
            raise HTTPException(status_code=400, detail="Invalid segment name.")
        path = os.path.join(_variant_dir(channel_number, "primary"), segment)
    # Read the segment in one go: ffmpeg deletes old segments and an
    # encoder restart clears the folder, so a file that existed at the
    # check could be gone by the time FileResponse opened it — an
    # unhandled 500 with a traceback (2026-10-01). Segments are ~1 MB.
    try:
        with open(path, "rb") as fh:
            body = fh.read()
    except (FileNotFoundError, IsADirectoryError):
        raise HTTPException(status_code=404, detail="Segment not found.")
    BroadcasterRegistry.shared().mark_viewer_alive(channel_number)
    media_type = (
        "application/vnd.apple.mpegurl"
        if segment.endswith(".m3u8")
        else "video/mp2t"
    )
    return Response(
        content=body,
        media_type=media_type,
        headers={"Cache-Control": "no-cache"},
    )


# ---------------------------------------------------------------------
# Channel list — picker UI driver
# ---------------------------------------------------------------------


@router.get("/channels")
async def list_channels(request: Request):
    """Return the list of channels viable for live broadcast. The UI
    uses this to render the picker. Filters out adult-gated channels
    (per existing AdultPinGate) — those need a separate gated
    surface to view live.

    Players proxy this to master so the channel list is always
    canonical (master's station DB). Defense-in-depth: the page
    itself already redirects to master, but bookmarks / scripts /
    the /system/livetv/status panel could hit this directly on a
    player and get a stale local list.
    """
    proxied = await proxy_get_to_master_if_player(request)
    if proxied is not None:
        return proxied
    try:
        from krevon.station_manager import StationManager
        manager = StationManager()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"StationManager: {e}")

    try:
        conf = manager.server_conf or {}
    except Exception:
        conf = {}
    if not bool(conf.get("livetv_enabled", True)):
        return JSONResponse({"enabled": False, "channels": []})

    # Channel types that broadcast cleanly via the v1 broadcaster:
    #   - standard:  video schedule via slot grid
    #   - playlist:  video schedule via algorithmic generator
    #                (variable-length blocks). Identical liquid_blocks
    #                shape, identical get_play_point lookup — no
    #                broadcaster changes needed.
    # Music / streaming / loop / web / emulator / guide all need
    # different code paths — see comments below. They get hidden
    # from the picker entirely so users don't try them and hit a
    # confusing 503.
    SUPPORTED_TYPES = {"standard", "playlist"}

    # Channel types deferred to a future broadcaster version, with
    # known-good design ideas for each:
    #   - music:    audio playlist + still image; no liquid_blocks,
    #               needs a music-specific feeder
    #   - streaming: source is already a remote HLS/RTMP — proxy or
    #               re-mux rather than transcode
    #   - loop:     adult silo; lives behind the PIN gate, separate
    #               gated surface
    #   - web/emulator/guide: interactive surfaces, not video pipelines

    channels = []
    for s in (manager.stations or []):
        ch = s.get("channel_number")
        if ch is None:
            continue
        try:
            ch_int = int(ch)
        except (TypeError, ValueError):
            continue
        # Respect the station-level hidden flag — operators set this
        # to mark channels that shouldn't surface in any picker
        # (game rental slots, adult loops, in-progress test stations).
        if bool(s.get("hidden")):
            continue
        # category="adult" stations are PIN-gated content; they
        # SHOULD never reach a non-gated picker even if hidden=False
        # was overlooked.
        if (s.get("category") or "").lower() == "adult":
            continue
        nt = (s.get("network_type") or "").lower()
        if nt not in SUPPORTED_TYPES:
            continue
        channels.append({
            "channel_number": ch_int,
            "network_name": s.get("network_name") or f"Ch {ch_int}",
            "network_type": nt,
        })
    channels.sort(key=lambda c: c["channel_number"])
    return JSONResponse({"enabled": True, "channels": channels})


# ---------------------------------------------------------------------
# Diagnostic / admin
# ---------------------------------------------------------------------


@router.get("/status")
async def status(request: Request):
    """Broadcaster registry snapshot. Proxies to master on players
    (the broadcaster only runs there; a player's local registry is
    always empty)."""
    proxied = await proxy_get_to_master_if_player(request)
    if proxied is not None:
        return proxied
    return JSONResponse({
        "broadcasters": BroadcasterRegistry.shared().status(),
    })


# ---------------------------------------------------------------------
# Release — explicit "I'm switching away" signal from the client
# ---------------------------------------------------------------------


@router.post("/channel/{channel_number}/release")
async def channel_release(channel_number: int, request: Request):
    """Browser tells master: "I'm done with this channel — feel free
    to tear down the broadcaster soon." Used in the livetv.html
    ``switchChannel`` handler + ``beforeunload`` so quick channel-
    flippers don't leave 5+ broadcasters alive for the full 60s
    idle timeout each.

    Master applies a small grace window (a few seconds, see
    ``_RELEASE_GRACE_SECONDS``) before actually killing — handles
    the double-click-back case cleanly. Returns 200 always (the
    client uses ``navigator.sendBeacon()`` which doesn't read
    response bodies anyway).

    On players: best-effort forward to master via async POST.
    sendBeacon doesn't care about the response, so failure here is
    silent. The page itself runs from master post-redirect anyway,
    so this path mostly fires only for stale clients hitting the
    player's IP directly.
    """
    if is_player():
        base = _master_url()
        if base:
            try:
                import asyncio
                import requests
                url = f"{base.rstrip('/')}{request.url.path}"
                # Fire-and-forget; the beacon doesn't read the reply.
                await asyncio.to_thread(
                    requests.post, url, timeout=5,
                )
            except Exception as e:  # noqa: BLE001
                _log.debug("release POST forward to master failed: %s", e)
        return JSONResponse({"ok": True})
    BroadcasterRegistry.shared().request_release(channel_number)
    return JSONResponse({"ok": True})
