"""In-browser TV Shows on demand — Phase A.1 playback endpoints.

Three endpoints share this module since they're all about playing a
library entry IN the browser (rather than dispatching it to a player
box's local mpv):

    GET  /library/entries/{uuid}/playable
        Aggregated metadata the web player needs in one round-trip:
        title, next episode, browser-compatibility verdict, available
        variants (original + any ready web-copies), the signed-in
        user's resume position. Avoids the alternative of 5 separate
        GETs to render an episode's playback card.

    GET  /library/entries/{uuid}/stream?variant=auto|original|web_720p
        Range-supporting byte stream of the selected variant (added
        in a follow-up commit in this same A.1 phase).

    POST /library/entries/{uuid}/web-copy
        Queue a Web 720p transcode of this source so the next playback
        attempt has a browser-friendly sibling (added in a follow-up).

All three are gated on the signed-in portal user. Anonymous access
is intentionally out of scope: continue-watching is per-user, web
copies cost CPU, and the existing TV Shows catalog is already
auth-gated.

2026-05-21.
"""
from __future__ import annotations

import logging
import os
import sqlite3
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from fastapi.responses import FileResponse, StreamingResponse

from krevon import auth as kauth
from krevon import db_util
from krevon.station_manager import StationManager
# Player→master forwarding (so on-TV resume/progress is shared fleet-wide).
from krevon.server.api.watch_progress import _is_player, _master_get

router = APIRouter(prefix="/library", tags=["web-playback"])
_log = logging.getLogger("Krevon.web_playback")


# Container extensions we treat as browser-playable across the major
# desktop + mobile browsers (Safari, Chrome, Firefox, Edge). H.264/AAC
# inside an mp4/m4v/mov is the universal baseline; everything else
# (mkv, avi, ts, webm, etc.) needs a web copy. We deliberately stay
# CONTAINER-only at v1 — codec probing requires ffprobe per file and
# isn't worth the IO. If a particular file is mp4-wrapped HEVC and a
# browser refuses it, the player surfaces the error + offers
# "Make web copy"; the user requests one and the next attempt uses
# the transcoded sibling.
_BROWSER_COMPAT_EXTS = frozenset({".mp4", ".m4v", ".mov"})

# Variants we'll ever expose. Phase A.1 ships web_720p only; the
# schema (web_variants.variant_label is free-form) tolerates future
# additions like web_480p without a migration.
_KNOWN_VARIANT_LABELS = ("web_720p",)


def _db_path() -> str:
    try:
        return (
            StationManager().server_conf.get("db_path")
            or "runtime/krevon_fluid.db"
        )
    except Exception:
        return "runtime/krevon_fluid.db"


def _require_user(request: Request) -> str:
    # current_user_or_player_local: a cookie session always wins; the
    # player's own on-TV webview (loopback + this boot's webview token) falls
    # back to the household user so the TV can play without a remote login.
    try:
        user = kauth.current_user_or_player_local(request)
    except Exception:  # noqa: BLE001
        user = None
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Sign in required to play library content in the browser.",
        )
    return user.id


def _is_browser_compatible_path(path: Optional[str]) -> bool:
    if not path:
        return False
    _, ext = os.path.splitext(path.lower())
    return ext in _BROWSER_COMPAT_EXTS


def _entry_row(conn, entry_uuid: str) -> Optional[sqlite3.Row]:
    """Return the library_entries row for `entry_uuid`, or None."""
    cur = conn.cursor()
    cur.execute(
        """
        SELECT uuid, realpath, path, title, show_title, season_number,
               episode_number, episode_title, episode_overview,
               episode_air_date, episode_still_path, derived_tag,
               duration, has_embedded_sub, tmdb_show_id,
               show_poster_url, image_url, file_size, category,
               preferred_audio_lang, preferred_subtitle_lang
          FROM library_entries
         WHERE uuid = ?
         LIMIT 1
        """,
        (entry_uuid,),
    )
    row = cur.fetchone()
    cur.close()
    return row


def _next_episode_for(conn, entry: sqlite3.Row) -> Optional[Dict[str, Any]]:
    """The episode that comes after `entry` in the same show, in the
    show's BROADCAST order — the order its channel sequences play
    (krevon/episode_order.py): a special sits where it aired. By number
    alone a binge skipped Attack on Titan's recap 'Since That Day' (S00E01,
    aired between S01E13 and S01E14), and finishing it went on to S01E01
    (2026-10-04). None at the show's last episode."""
    from krevon.episode_order import broadcast_order
    derived_tag = entry["derived_tag"]
    season = entry["season_number"]
    episode = entry["episode_number"]
    if not derived_tag or season is None or episode is None:
        return None
    keys = entry.keys()
    uid = entry["uuid"] if "uuid" in keys else (
        entry["entry_uuid"] if "entry_uuid" in keys else None)
    cur = conn.cursor()
    cur.execute(
        """
        SELECT uuid, realpath, season_number, episode_number, episode_title,
               duration, episode_still_path, episode_air_date, tmdb_show_id
          FROM library_entries
         WHERE category = 'shows' AND derived_tag = ?
           AND season_number IS NOT NULL AND episode_number IS NOT NULL
        """,
        (derived_tag,),
    )
    rows = [dict(r) for r in cur.fetchall()]
    cur.close()
    order = broadcast_order(rows)
    at = next((i for i, r in enumerate(order) if uid and r["uuid"] == uid),
              None)
    if at is None:
        at = next((i for i, r in enumerate(order)
                   if r["season_number"] == season
                   and r["episode_number"] == episode), None)
    if at is None or at + 1 >= len(order):
        return None
    nxt = order[at + 1]
    return {
        "uuid": nxt["uuid"],
        "season_number": nxt["season_number"],
        "episode_number": nxt["episode_number"],
        "episode_title": nxt["episode_title"],
        "duration_seconds": float(nxt["duration"]) if nxt["duration"] is not None else None,
        "episode_still_path": nxt["episode_still_path"],
    }


def _variants_for(conn, source_uuid: str,
                  original_path: Optional[str],
                  original_size: Optional[int]) -> List[Dict[str, Any]]:
    """Build the variants list for the playable response.

    Phase C ships two variants, ordered so `_recommend_variant`
    picks HLS first:

      - `hls` (default): on-the-fly transcoded HLS. Universal codec
        coverage, instant random-access scrubbing via segment-on-demand.
      - `original`: direct byte-range stream of the source file. Only
        playable when the container is browser-friendly (mp4/m4v/mov);
        kept in the list as a manual fallback the user can pick from
        the variant menu when they want to avoid the transcoder.

    `conn` is unused but kept in the signature so callers don't
    need to thread connection state separately — once Phase C
    settles we can prune it."""
    del conn  # noqa: F841 — see docstring
    return [{
        # HLS variant — `kind: 'hls'` tells the player to POST `url` to
        # spin up a session and use the returned playlist URL as the
        # actual media source. browser_compatible=True by construction
        # (we always emit h264/aac TS segments).
        "label": "hls",
        "status": "ready",
        "kind": "hls",
        "browser_compatible": True,
        "url": f"/library/entries/{source_uuid}/hls/start",
    }, {
        "label": "original",
        "status": "ready",
        "browser_compatible": _is_browser_compatible_path(original_path),
        "size_bytes": int(original_size) if original_size is not None else None,
        "url": f"/library/entries/{source_uuid}/stream?variant=original",
    }]


def _recommend_variant(variants: List[Dict[str, Any]]) -> Tuple[Optional[str], bool]:
    """Pick the default variant for the web player.

    HLS is the universal default — it covers every container/codec
    via on-the-fly transcode. The second tuple element is a frozen-
    False kept for response-shape stability; clients can stop reading
    `needs_web_copy` from /playable, the field is always False now.
    """
    for v in variants:
        if v.get("kind") == "hls" and v.get("status") == "ready":
            return v["label"], False
    for v in variants:
        if v["label"] == "original" and v.get("browser_compatible"):
            return "original", False
    return None, False


def _resume_for(conn, user_id: str, entry_uuid: str) -> Tuple[float, bool]:
    """Return (position_seconds, completed) from watch_progress for
    this user+entry. (0, False) when nothing is stored yet. Completed
    rows still report their position so the UI can offer a rewatch
    "Start over" affordance — the `completed` bool tells autoplay-next
    to treat the episode as done."""
    cur = conn.cursor()
    cur.execute(
        "SELECT position_seconds, completed_at "
        "  FROM watch_progress "
        " WHERE user_id = ? AND entry_uuid = ?",
        (user_id, entry_uuid),
    )
    row = cur.fetchone()
    cur.close()
    if row is None:
        return 0.0, False
    pos = float(row[0] or 0)
    completed = row[1] is not None
    return pos, completed


# ---------------------------------------------------------------------
# Range-supporting stream endpoint
# ---------------------------------------------------------------------

# 1 MiB chunks: cheap on memory, large enough that the per-iteration
# overhead of the StreamingResponse generator stays in the noise. The
# browser's <video> element typically asks for ~5-20 MB ranges so each
# Range request covers many chunks.
_STREAM_CHUNK_BYTES = 1 << 20

# Coarse MIME hint by extension. Browsers actually use the file's
# magic bytes, but a correct hint shortens the time-to-first-frame on
# some implementations.
_MIME_BY_EXT = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mov": "video/quicktime",
    ".mkv": "video/x-matroska",
    ".webm": "video/webm",
    ".ts": "video/mp2t",
    ".avi": "video/x-msvideo",
}


def _media_root() -> str:
    """Match library_io's convention — paths are relative to the
    process working dir (usually /app in the container, the repo root
    in dev). realpath is already absolute; path may be relative."""
    return os.getcwd()


def _resolve_variant_file(conn, source_uuid: str,
                          variant: str) -> Tuple[Optional[str], Optional[int]]:
    """Return (absolute_path, size_bytes) for the requested variant,
    or (None, None) if no playable file exists.

    Post Phase-C, only `original` (direct byte-range stream of the
    source) is a real file variant. HLS playback goes through the
    /hls/start endpoint instead. `auto` is kept as an alias for
    `original` so any legacy caller still works."""
    if variant in ("original", "auto"):
        cur = conn.cursor()
        cur.execute(
            "SELECT realpath, path, file_size FROM library_entries "
            "WHERE uuid = ?",
            (source_uuid,),
        )
        row = cur.fetchone()
        cur.close()
        if row is None:
            return None, None
        rp, p, sz = row
        return (rp or (os.path.join(_media_root(), p) if p else None),
                int(sz) if sz is not None else None)
    return None, None


def _parse_range(header: Optional[str], total: int) -> Optional[Tuple[int, int]]:
    """RFC-7233 Range: bytes=START-[END]. Returns (start, end_inclusive)
    on success, None to fall through to a 200 full-content response.
    Multi-range requests (rare; <video> never sends them) → None."""
    if not header or "," in header:
        return None
    if not header.startswith("bytes="):
        return None
    spec = header[len("bytes="):].strip()
    try:
        start_s, end_s = spec.split("-", 1)
    except ValueError:
        return None
    if start_s == "":
        # Suffix: bytes=-N → last N bytes
        try:
            n = int(end_s)
        except ValueError:
            return None
        if n <= 0:
            return None
        start = max(0, total - n)
        end = total - 1
    else:
        try:
            start = int(start_s)
        except ValueError:
            return None
        if end_s == "":
            end = total - 1
        else:
            try:
                end = int(end_s)
            except ValueError:
                return None
        if end >= total:
            end = total - 1
    if start < 0 or start >= total or end < start:
        return None
    return start, end


def _file_chunks(path: str, start: int, end: int):
    """Stream [start, end] inclusive in _STREAM_CHUNK_BYTES chunks.
    Caller already validated the file exists; an IOError mid-stream
    just truncates the response (the browser will retry the range)."""
    with open(path, "rb") as f:
        f.seek(start)
        remaining = end - start + 1
        while remaining > 0:
            data = f.read(min(_STREAM_CHUNK_BYTES, remaining))
            if not data:
                break
            remaining -= len(data)
            yield data


@router.get("/entries/{entry_uuid}/stream")
def stream_entry(entry_uuid: str,
                 request: Request,
                 variant: str = Query("auto"),
                 range: Optional[str] = Header(default=None)):
    """Range-supporting byte stream of the requested variant. The web
    player's <video> element fires Range requests during seek; this
    handler honors them with a 206 Partial Content response so seeks
    don't have to re-download from byte 0.

    Auth: signed-in portal user only (same as /playable). variant=
    'auto' (default) prefers a ready web copy over the original."""
    _require_user(request)

    with db_util.connect_db(_db_path()) as conn:
        path, _size = _resolve_variant_file(conn, entry_uuid, variant)
    if not path or not os.path.exists(path):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                f"No playable file for entry {entry_uuid!r} variant {variant!r}. "
                "Source missing or web copy not yet ready."
            ),
        )
    try:
        total = os.path.getsize(path)
    except OSError as e:
        _log.warning("stat failed for %s: %s", path, e)
        raise HTTPException(status_code=500, detail="Source file unavailable.") from e

    _, ext = os.path.splitext(path.lower())
    media_type = _MIME_BY_EXT.get(ext, "application/octet-stream")

    rng = _parse_range(range, total)
    headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "private, max-age=0, no-store",
    }
    if rng is None:
        # No Range header (or unparseable) → full 200 response, still
        # streaming chunks (memory-friendly for large files).
        headers["Content-Length"] = str(total)
        return StreamingResponse(
            _file_chunks(path, 0, total - 1),
            status_code=200, media_type=media_type, headers=headers,
        )

    start, end = rng
    headers["Content-Range"] = f"bytes {start}-{end}/{total}"
    headers["Content-Length"] = str(end - start + 1)
    return StreamingResponse(
        _file_chunks(path, start, end),
        status_code=206, media_type=media_type, headers=headers,
    )


@router.get("/tv-shows/{derived_tag}/playback-meta")
def get_show_playback_meta(derived_tag: str, request: Request):
    """Per-episode playback state for the signed-in user, in one
    round-trip — so show.html can render the episode grid with
    resume / completed badges without N round-trips.

    Returns a dict keyed by entry_uuid → state. Episodes the user
    has never touched still appear with neutral defaults; this means
    a 200-episode show is one ~25kb response, not 200 GETs.

    Phase C dropped the web_variants join — every file plays via HLS
    so per-episode 'needs web copy' is no longer a state we report."""
    user_id = _require_user(request)
    # Player: per-episode badges come from the MASTER (shared fleet state).
    if _is_player():
        from urllib.parse import quote
        data = _master_get("/library/tv-shows/" + quote(derived_tag, safe="")
                           + "/playback-meta")
        if data is not None:
            return data
    with db_util.connect_db(_db_path()) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute(
            """
            SELECT le.uuid AS entry_uuid,
                   le.duration AS duration_seconds,
                   wp.position_seconds AS position_seconds,
                   wp.completed_at AS completed_at,
                   wp.updated_at AS updated_at
              FROM library_entries le
              LEFT JOIN watch_progress wp
                ON wp.entry_uuid = le.uuid AND wp.user_id = ?
             WHERE le.category = 'shows' AND le.derived_tag = ?
            """,
            (user_id, derived_tag),
        )
        rows = cur.fetchall()
        cur.close()

    out = {}
    for r in rows:
        eu = r["entry_uuid"]
        if not eu:
            continue
        out[eu] = {
            "entry_uuid": eu,
            "position_seconds": float(r["position_seconds"] or 0),
            "duration_seconds": (
                float(r["duration_seconds"])
                if r["duration_seconds"] is not None else None
            ),
            "completed": r["completed_at"] is not None,
            # When it was last watched — Resume goes by the newest, not
            # the furthest-in (a paused-at-the-office episode used to win).
            "updated_at": r["updated_at"],
        }
    return {"derived_tag": derived_tag, "entries": out}


@router.get("/entries/{entry_uuid}/mv-strap.png")
def get_music_video_strap(entry_uuid: str):
    """Rendered MTV-style info strap PNG for a music video, or 404 if this
    entry isn't a classified music video. Players overlay it during the
    first + last 15s of playback. Cached + content-keyed on the master."""
    with db_util.connect_db(_db_path()) as conn:
        conn.row_factory = sqlite3.Row
        entry = _entry_row(conn, entry_uuid)
    if entry is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail=f"No library entry with uuid {entry_uuid!r}.")
    realpath = entry["realpath"] or entry["path"]
    try:
        from krevon import music_video_strap as mvs
        out = mvs.ensure_strap_rendered(realpath)
    except Exception:  # noqa: BLE001
        out = None
    if not out or not os.path.isfile(out):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="Not a classified music video.")
    return FileResponse(out, media_type="image/png")


# -----------------------------------------------------------------------
# Music-video manual controls (master-only): re-enrich a station, status,
# per-item classification override + refetch.
# -----------------------------------------------------------------------

def _mv_station_folder(network_name: str) -> Optional[str]:
    """The content folder (playlist_dir / content_dir) of a station by
    network_name, or None."""
    try:
        from krevon.station_manager import StationManager
        for st in (StationManager().stations or []):
            if st.get("network_name") == network_name:
                return (st.get("playlist_dir") or st.get("content_dir")
                        or "").strip() or None
    except Exception:  # noqa: BLE001
        pass
    return None


@router.get("/music-videos/stations")
def music_video_stations():
    """Stations that have music-video info enabled (for the management
    page's station selector). Returns [{network_name, channel_number}]."""
    out = []
    try:
        from krevon.station_manager import StationManager
        for st in (StationManager().stations or []):
            if st.get("music_video_info"):
                out.append({
                    "network_name": st.get("network_name"),
                    "channel_number": st.get("channel_number"),
                })
    except Exception:  # noqa: BLE001
        pass
    out.sort(key=lambda s: (s.get("channel_number") or 0))
    return {"stations": out}


@router.get("/music-videos/status")
def music_video_status(network_name: str = Query(...)):
    """Enrichment progress counts for a music-video station's folder."""
    folder = _mv_station_folder(network_name)
    if not folder:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="No content folder for that station.")
    from krevon.library_io import LibraryIO
    return {"station": network_name, "folder": folder,
            **LibraryIO().mv_status_for_folder(folder)}


@router.post("/music-videos/re-enrich", dependencies=[Depends(kauth.require_admin)])
async def music_video_re_enrich(request: Request):
    """Re-open enrichment for a station's music videos (resets attempt
    counters so the agent re-attempts any with missing fields). Body:
    {"network_name": "MTV"}."""
    from krevon.server.api.role_guard import require_master
    require_master()
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body.")
    name = (body or {}).get("network_name")
    folder = _mv_station_folder(name) if name else None
    if not folder:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="No content folder for that station.")
    from krevon.library_io import LibraryIO
    io = LibraryIO()
    n = io.reset_mv_enrichment(folder)
    return {"status": "ok", "station": name, "reset": n,
            **io.mv_status_for_folder(folder)}


@router.post("/entries/{entry_uuid}/mv-override", dependencies=[Depends(kauth.require_admin)])
async def music_video_override(entry_uuid: str, request: Request):
    """Set the manual classification pin. Body: {"value": 1|0|null}
    (1 = force music video, 0 = force exclude, null = auto)."""
    from krevon.server.api.role_guard import require_master
    require_master()
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body.")
    value = (body or {}).get("value", "missing")
    if value not in (0, 1, None):
        raise HTTPException(status_code=400,
                            detail="value must be 1, 0, or null.")
    from krevon.library_io import LibraryIO
    if not LibraryIO().set_mv_override(entry_uuid, value):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="No such entry.")
    return {"status": "ok", "uuid": entry_uuid, "override": value}


@router.post("/entries/{entry_uuid}/mv-refetch", dependencies=[Depends(kauth.require_admin)])
def music_video_refetch(entry_uuid: str):
    """Force a fresh enrichment of one entry now (resets the attempt cap,
    re-pulls IMVDb + MusicBrainz). Returns the resolved fields."""
    from krevon.server.api.role_guard import require_master
    require_master()
    with db_util.connect_db(_db_path()) as conn:
        conn.row_factory = sqlite3.Row
        entry = _entry_row(conn, entry_uuid)
    if entry is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="No such entry.")
    realpath = entry["realpath"] or entry["path"]
    from krevon.library_io import LibraryIO
    from krevon import music_video_enricher as mve
    io = LibraryIO()
    io.reset_mv_attempts_for_uuid(entry_uuid)
    info = mve.enrich_realpath(realpath, io=io)
    return {"status": "ok", "uuid": entry_uuid, **(info or {})}


@router.post("/entries/{entry_uuid}/mv-fields", dependencies=[Depends(kauth.require_admin)])
async def music_video_set_fields(entry_uuid: str, request: Request):
    """Manually override strap fields for one entry. Body:
    {"fields": {"mv_album": "Nevermind", "mv_label": "DGC Records", ...}}.
    Allowed keys: mv_artist, mv_title, mv_album, mv_director, mv_label,
    mv_year. A "" value CLEARS that field's override (reverts to auto).
    Manual values win + survive re-enrichment. Re-renders the strap on the
    next request (content-keyed)."""
    from krevon.server.api.role_guard import require_master
    require_master()
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body.")
    fields = (body or {}).get("fields")
    if not isinstance(fields, dict) or not fields:
        raise HTTPException(status_code=400,
                            detail="Body must include a non-empty 'fields' object.")
    allowed = {"mv_artist", "mv_title", "mv_album", "mv_director",
               "mv_label", "mv_year"}
    bad = set(fields) - allowed
    if bad:
        raise HTTPException(status_code=400,
                            detail=f"Unknown field(s): {', '.join(sorted(bad))}.")
    from krevon.library_io import LibraryIO
    manual = LibraryIO().set_mv_manual_fields(entry_uuid, fields)
    if manual is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="No such entry.")
    return {"status": "ok", "uuid": entry_uuid, "manual": manual}


@router.get("/music-videos")
def music_video_list(network_name: str = Query(...),
                     filter: str = Query("all"),
                     search: str = Query(""),
                     limit: int = Query(1000, ge=1, le=5000),
                     offset: int = Query(0, ge=0)):
    """Rows for the Music Videos management page — every file under a
    music-video station's folder with its resolved mv_* fields, effective
    classification, completeness, and manual-pin state. Filterable +
    searchable. Master-only (it exposes operator controls)."""
    from krevon.server.api.role_guard import require_master
    require_master()
    folder = _mv_station_folder(network_name)
    if not folder:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="No content folder for that station.")
    from krevon.library_io import LibraryIO
    io = LibraryIO()
    data = io.list_music_videos_for_folder(
        folder, filt=filter, search=search, limit=limit, offset=offset)
    return {"station": network_name, "folder": folder,
            "filter": filter, "search": search,
            "limit": limit, "offset": offset, **data}


@router.get("/entries/{entry_uuid}/mv-thumb.png")
def get_music_video_thumb(entry_uuid: str):
    """Small strap-over-frame preview for the Music Videos management page:
    one extracted video frame with the MTV strap composited on top, so the
    operator sees exactly how the overlay sits on this video. Niced +
    cached. 404 if the entry isn't a classified music video."""
    with db_util.connect_db(_db_path()) as conn:
        conn.row_factory = sqlite3.Row
        entry = _entry_row(conn, entry_uuid)
    if entry is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail=f"No library entry with uuid {entry_uuid!r}.")
    realpath = entry["realpath"] or entry["path"]
    try:
        from krevon import music_video_thumb as mvt
        out = mvt.ensure_thumb_rendered(realpath)
    except Exception:  # noqa: BLE001
        out = None
    if not out or not os.path.isfile(out):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="Not a classified music video.")
    return FileResponse(out, media_type="image/png")


def _resolve_and_queue_episode(request: Request, entry_uuid: str) -> dict:
    """Resolve a library entry to a master-direct stream URL, look up the
    household user's resume position (from the master, shared fleet-wide),
    discover sidecar subs, and queue a `play_file` command on the tuner
    (content_type='tvshow'). Shared by play-native (the OK press) and
    play-next (autoplay on episode end). Raises HTTPException on a missing
    entry or unplayable path."""
    try:
        _user = kauth.current_user_or_player_local(request)
        user_id = _user.id if _user else None
    except Exception:  # noqa: BLE001
        user_id = None

    resume_seconds = 0.0
    duration_seconds: Optional[float] = None
    with db_util.connect_db(_db_path()) as conn:
        conn.row_factory = sqlite3.Row
        entry = _entry_row(conn, entry_uuid)
        if entry is None and _is_player():
            # Filed since this box's hourly library sync: the master
            # knows it (the TV Shows page listed it from there).
            from urllib.parse import quote
            entry = _master_get("/library/entries/"
                                + quote(entry_uuid, safe="")
                                + "/playback-entry")
        if entry is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No library entry with uuid {entry_uuid!r}.",
            )
        try:
            duration_seconds = (
                float(entry["duration"]) if entry["duration"] is not None else None
            )
        except Exception:  # noqa: BLE001
            duration_seconds = None
        # Resume where the user left off — unless the episode was finished
        # (completed → start over) or barely started (<10s isn't worth a
        # resume; just play from the top).
        if user_id:
            try:
                # Player: read the resume point from the MASTER so you can
                # pick up an episode you started on another TV. Fall back to
                # the local replica if the master is briefly unreachable.
                md = None
                if _is_player():
                    from urllib.parse import quote
                    md = _master_get("/watch-progress/"
                                     + quote(entry_uuid, safe=""))
                if md is not None:
                    pos = float(md.get("position_seconds") or 0)
                    completed = md.get("completed_at") is not None
                else:
                    pos, completed = _resume_for(conn, user_id, entry_uuid)
                if not completed and pos > 10:
                    resume_seconds = pos
            except Exception:  # noqa: BLE001
                resume_seconds = 0.0

    wire = entry["path"] or entry["realpath"]
    if not wire:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Library entry has no media path.",
        )

    # Resolve to this box's playable form: a master-direct HTTP URL (the
    # player streams from the master) or a local mount path. mpv plays
    # either; only validate existence for real local paths.
    from krevon import media_path
    src = media_path.resolve_library_path(wire)
    is_url = isinstance(src, str) and (
        src.startswith("http://") or src.startswith("https://")
    )
    if not is_url and not os.path.exists(src):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"File not found: {src} (from {wire}).",
        )

    # Best-effort sidecar subtitle discovery (CC button opts in), as PPV does.
    try:
        from krevon.server.api.ppv import _discover_sidecar_subs
        sidecar = _discover_sidecar_subs(src)
    except Exception:  # noqa: BLE001
        sidecar = []

    try:
        request.app.state.player_command_queue.put({
            "command": "play_file",
            "file_path": src,
            "content_type": "tvshow",
            "sidecar_subs": sidecar,
            # Resume + progress-recording context consumed by the tuner
            # (_play_and_wait → _record_tvshow_progress). entry_uuid also
            # drives autoplay-next (the tuner asks /play-next for it on EOF).
            "entry_uuid": entry_uuid,
            "resume_seconds": resume_seconds,
            "user_id": user_id,
            "duration_seconds": duration_seconds,
            "db_path": _db_path(),
        })
    except Exception as e:  # noqa: BLE001
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Could not queue playback: {e}",
        )
    # Register the segment context (intro/credits markers + the pre-
    # resolved next-episode card payload) for the overlay watcher.
    # Best-effort: a miss just means no Skip Intro pill / the card
    # raises at EOF like before.
    try:
        _register_segment_context(entry_uuid, src, duration_seconds)
    except Exception as e:  # noqa: BLE001
        _log.debug("segment context registration failed for %s: %s",
                   entry_uuid, e)
    return {"success": True, "entry_uuid": entry_uuid,
            "resume_seconds": resume_seconds}


def _register_segment_context(entry_uuid: str, src: str,
                              duration_seconds: Optional[float]) -> None:
    """Hand the player overlay watcher everything it needs for this
    playback: the detected intro/credits windows (media_segments —
    synced from the master; the table may not exist on a player that
    hasn't synced since the feature shipped) and the next episode's
    card payload, resolved ONCE here so nothing is looked up mid-play."""
    intro = credits = recap = None
    nxt = None
    show_title = ""
    with db_util.connect_db(_db_path()) as conn:
        conn.row_factory = sqlite3.Row
        entry = _entry_row(conn, entry_uuid)
        if entry is None:
            return
        show_title = entry["show_title"] or entry["title"] or ""
        try:
            for r in conn.execute(
                    "SELECT segment_type, start_s, end_s FROM "
                    "media_segments WHERE path = ?",
                    (entry["realpath"],)).fetchall():
                if r["segment_type"] == "intro":
                    intro = (float(r["start_s"]), float(r["end_s"]))
                elif r["segment_type"] == "credits":
                    credits = (float(r["start_s"]), float(r["end_s"]))
                elif r["segment_type"] == "recap":
                    recap = (float(r["start_s"]), float(r["end_s"]))
        except sqlite3.OperationalError:
            pass   # table not synced to this box yet
        nxt = _next_episode_for(conn, entry)
    payload = None
    if nxt and nxt.get("uuid"):
        payload = {
            "show_title": show_title,
            "season_number": nxt.get("season_number") or 0,
            "episode_number": nxt.get("episode_number") or 0,
            "episode_title": nxt.get("episode_title") or "",
            "still_url": _still_card_url(nxt.get("episode_still_path")),
        }
    from krevon.server.api import player as _player
    _player.set_playback_segments(
        src=src, entry_uuid=entry_uuid,
        duration=duration_seconds or 0.0,
        intro=intro, credits=credits, recap=recap,
        next_payload=payload)


@router.post("/entries/{entry_uuid}/play-native")
def play_native(entry_uuid: str, request: Request):
    """Play a library entry on the player's OWN mpv (which streams from
    the master at full quality) — the on-TV TV Shows path. No credit gate
    (that's PPV-only). The tuner plays it once with content_type='tvshow'
    and, on end-of-file, autoplays the next episode (or returns to the
    originating web channel at the end of the show)."""
    from krevon.server.api.role_guard import require_local_player
    require_local_player()
    return _resolve_and_queue_episode(request, entry_uuid)


@router.post("/entries/{entry_uuid}/play-next")
def play_next(entry_uuid: str, request: Request):
    """Autoplay-next. When an episode finishes, the tuner calls this to roll
    straight into the NEXT episode of the same show (same-season next, then
    the first of the next season). Queues the next episode and returns
    {played: True, entry_uuid: <next>}; at the end of the show returns
    {played: False} and the tuner falls back to the channel."""
    from krevon.server.api.role_guard import require_local_player
    require_local_player()
    with db_util.connect_db(_db_path()) as conn:
        conn.row_factory = sqlite3.Row
        entry = _entry_row(conn, entry_uuid)
        if entry is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No library entry with uuid {entry_uuid!r}.",
            )
        nxt = _next_episode_for(conn, entry)
    if not nxt or not nxt.get("uuid"):
        return {"played": False, "end_of_show": True}
    res = _resolve_and_queue_episode(request, nxt["uuid"])
    return {"played": True, "entry_uuid": nxt["uuid"],
            "resume_seconds": res.get("resume_seconds", 0)}


# Default on-screen dwell (seconds) for the "Up Next" card before the
# next episode auto-plays. Netflix-ish; the tuner counts it down and
# Back cancels / OK skips it. Tunable in one place.
_UP_NEXT_SECONDS = 10


def _still_card_url(path: Optional[str]) -> str:
    """Resolve an episode_still_path into an ABSOLUTE url the Qt / SwiftUI
    Up Next card can load directly (it fetches the image itself, not
    through the page's relative resolution). Mirrors the show_tv.html
    resolveImg() rule: full URLs pass through; site paths
    (/library, /static, /media — locally-cached art) point at this
    player's loopback (which proxies to the master with the right auth);
    everything else is a TMDB path fragment → the public image CDN."""
    p = (path or "").strip()
    if not p:
        return ""
    if p.startswith("http://") or p.startswith("https://"):
        return p
    if p.startswith(("/library/", "/static/", "/media/")):
        # server_port, not "port" — no config has a "port" key, so this
        # was always 7979 whatever the player listened on.
        try:
            from krevon import listen_port
            port = listen_port.port(StationManager().server_conf)
        except Exception:  # noqa: BLE001
            port = listen_port.port()
        return f"http://127.0.0.1:{port}{p}"
    # TMDB path fragment ("/abc.jpg" or "abc.jpg").
    return "https://image.tmdb.org/t/p/w780" + (p if p.startswith("/") else "/" + p)


@router.post("/entries/{entry_uuid}/up-next-card")
def up_next_card(entry_uuid: str, request: Request):
    """Raise the on-TV 'Up Next' countdown card for the episode that
    follows `entry_uuid`, and report whether there IS a next episode so
    the tuner knows whether to run a countdown before autoplaying. The
    card itself is drawn by the local Qt player (overlay/state); this
    just resolves the next-episode metadata + still and marks the
    overlay. Player-only (the master never renders a card)."""
    from krevon.server.api.role_guard import require_local_player
    require_local_player()
    with db_util.connect_db(_db_path()) as conn:
        conn.row_factory = sqlite3.Row
        entry = _entry_row(conn, entry_uuid)
        if entry is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No library entry with uuid {entry_uuid!r}.",
            )
        nxt = _next_episode_for(conn, entry)
        # Same show → the finished entry's show_title is the next ep's too.
        show_title = entry["show_title"] or entry["title"] or ""
    if not nxt or not nxt.get("uuid"):
        return {"has_next": False}
    try:
        from krevon.server.api import player as _player
        if _player.credits_card_was_shown(entry_uuid):
            # The credits-timed card already counted this episode down
            # while it played — no second countdown at EOF, roll now.
            return {"has_next": True, "next_uuid": nxt["uuid"],
                    "seconds": 0}
        _player._mark_up_next_overlay(
            seconds=_UP_NEXT_SECONDS,
            show_title=show_title,
            season_number=nxt.get("season_number") or 0,
            episode_number=nxt.get("episode_number") or 0,
            episode_title=nxt.get("episode_title") or "",
            still_url=_still_card_url(nxt.get("episode_still_path")),
        )
    except Exception as e:  # noqa: BLE001
        _log.debug("up-next-card overlay mark failed: %s", e)
    return {"has_next": True, "next_uuid": nxt["uuid"],
            "seconds": _UP_NEXT_SECONDS}


@router.post("/up-next/hide")
def up_next_card_hide():
    """Clear the Up Next card. The tuner calls this the instant it
    leaves the countdown (Back-cancel / OK-now / elapsed) so the card
    never lingers over the next episode or the hub. Player-only."""
    from krevon.server.api.role_guard import require_local_player
    require_local_player()
    try:
        from krevon.server.api import player as _player
        _player._hide_up_next_overlay()
    except Exception as e:  # noqa: BLE001
        _log.debug("up-next-card hide failed: %s", e)
    return {"ok": True}


@router.get("/entries/{entry_uuid}/playable")
def get_playable(entry_uuid: str, request: Request):
    """Everything the web player needs in one call. See module
    docstring for the response shape."""
    user_id = _require_user(request)

    with db_util.connect_db(_db_path()) as conn:
        conn.row_factory = sqlite3.Row
        entry = _entry_row(conn, entry_uuid)
        if entry is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No library entry with uuid {entry_uuid!r}.",
            )

        nxt = _next_episode_for(conn, entry)
        variants = _variants_for(
            conn, entry_uuid,
            original_path=entry["realpath"] or entry["path"],
            original_size=entry["file_size"],
        )
        recommended, needs_web_copy = _recommend_variant(variants)
        resume_at, completed = _resume_for(conn, user_id, entry_uuid)

    # Display title preference: "S01E03 — Episode Title" when we have
    # season + episode + episode title; else fall back to the
    # filename-derived title. Show title is reported separately so
    # the player can render two lines.
    season = entry["season_number"]
    episode = entry["episode_number"]
    ep_title = entry["episode_title"]
    if season is not None and episode is not None:
        if ep_title:
            display_title = f"S{int(season):02d}E{int(episode):02d} — {ep_title}"
        else:
            display_title = f"S{int(season):02d}E{int(episode):02d}"
    else:
        display_title = entry["title"] or "Untitled"

    return {
        "entry_uuid": entry_uuid,
        "title": display_title,
        "show_title": entry["show_title"],
        "derived_tag": entry["derived_tag"],
        "season_number": season,
        "episode_number": episode,
        "episode_title": ep_title,
        "episode_overview": entry["episode_overview"],
        "episode_air_date": entry["episode_air_date"],
        "episode_still_path": entry["episode_still_path"],
        "duration_seconds": float(entry["duration"]) if entry["duration"] is not None else None,
        "show_poster_url": entry["show_poster_url"],
        "image_url": entry["image_url"],
        "has_embedded_sub": bool(entry["has_embedded_sub"]),
        "next_episode": nxt,
        "variants": variants,
        "recommended_variant": recommended,
        "needs_web_copy": needs_web_copy,
        "resume_at_seconds": resume_at,
        "completed": completed,
    }


# ----------------------------------------------------------------------
# Phase C.2 — On-the-fly HLS transcode for any library entry.
#
# Mirrors PPV's /ppv/stream/{start,playlist,segment,stop} pipeline but
# keyed by library_entries.uuid and gated on portal auth (no rental
# ledger). Reuses the same BroadcasterRegistry singleton PPV uses — one
# process-wide concurrency cap covers BOTH library streams + PPV
# rentals, so a busy household can't melt the NAS by accident.
#
# Token model: HMAC-signed by krevon.ppv_stream_tokens.mint_token. We
# repurpose the token's `basename` slot to carry the library entry
# uuid; the field name is just an opaque identifier the signer doesn't
# interpret. Each playlist + segment fetch re-verifies the HMAC and
# cross-checks the uuid in the URL matches the one in the token, so a
# captured token can't serve a different entry's stream.
# ----------------------------------------------------------------------


def _hls_token_id(token: str) -> str:
    """Stable per-session id derived from a token (matches PPV's
    `_token_id`). Used as the registry key + segment-dir name."""
    import hashlib
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:12]


def _verify_hls_token(token: str, entry_uuid: str) -> Tuple[Any, str]:
    """Verify HMAC + that the token was signed for this exact entry
    uuid. Returns (parsed_token, token_id). 401/403 on failure."""
    from krevon.ppv_stream_tokens import verify_token, TokenError
    try:
        parsed = verify_token(token)
    except TokenError as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"bad token: {e}",
        )
    if parsed.basename != entry_uuid:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="token does not match this entry",
        )
    return parsed, _hls_token_id(token)


@router.post("/entries/{entry_uuid}/hls/start")
def hls_start(entry_uuid: str, request: Request) -> Dict[str, Any]:
    """Provision an on-demand HLS session for `entry_uuid`. Returns a
    signed token + playlist URL. The playlist covers the whole file
    (static, generated from library_entries.duration); each segment
    is encoded JIT on first GET so the user can scrub anywhere in
    the timeline without waiting for a sequential encoder to catch up.

    Auth: requires a signed-in portal user. Subsequent playlist +
    segment fetches use the token in the URL — HMAC-verified +
    cross-checked against the entry uuid each time.
    """
    _require_user(request)

    with db_util.connect_db(_db_path()) as conn:
        conn.row_factory = sqlite3.Row
        entry = _entry_row(conn, entry_uuid)
    if entry is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No library entry with uuid {entry_uuid!r}.",
        )
    realpath = entry["realpath"] or entry["path"]
    if not realpath or not os.path.isfile(realpath):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Source file not found on disk.",
        )
    duration = entry["duration"]
    if duration is None or float(duration) <= 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Entry has no duration recorded; cannot build HLS playlist.",
        )

    from krevon.ppv_stream_tokens import mint_token
    from krevon import web_hls
    # Reuse PPV's broadcaster-config reader so operator tuning (height,
    # bitrate, x264 preset, max_concurrent) applies uniformly to PPV
    # rentals + library streams.
    from krevon.server.api.ppv import _broadcaster_config

    token = mint_token(entry_uuid)
    tid = _hls_token_id(token)
    bc_cfg = _broadcaster_config()
    try:
        _pref_lang = (entry["preferred_audio_lang"]
                      if "preferred_audio_lang" in entry.keys() else None)
        _pref_sub = (entry["preferred_subtitle_lang"]
                     if "preferred_subtitle_lang" in entry.keys() else None)
    except Exception:
        _pref_lang = None
        _pref_sub = None
    try:
        sess = web_hls.get_registry().start(
            token_id=tid,
            entry_uuid=entry_uuid,
            source_realpath=realpath,
            duration_seconds=float(duration),
            broadcaster_config=bc_cfg,
            preferred_audio_lang=_pref_lang,
            preferred_subtitle_lang=_pref_sub,
        )
    except Exception as e:  # noqa: BLE001
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Couldn't start stream session: {e}",
        )
    # Master playlist is always the entry — it advertises every
    # quality variant + every subtitle track, and hls.js follows
    # links from there to the per-variant media playlists and
    # segments.
    return {
        "ok": True,
        "kind": "hls",
        "token": token,
        "token_id": tid,
        "stream_url": f"/library/entries/{entry_uuid}/hls/{token}/master.m3u8",
        "subtitle_tracks": [
            {"idx": t.idx, "label": t.label, "lang": t.lang,
             "source": t.source}
            for t in sess.subtitle_tracks
        ],
        "qualities": [
            {"name": q.name, "height": q.height,
             "bitrate_kbps": q.bitrate_kbps}
            for q in sess.qualities
        ],
        "default_quality": (sess.default_quality.name
                            if sess.default_quality else None),
    }


@router.get("/entries/{entry_uuid}/hls/{token}/master.m3u8")
def hls_master(entry_uuid: str, token: str):
    """Master playlist — references every quality variant + every
    subtitle track. Always the entry URL handed back by /hls/start."""
    _parsed, tid = _verify_hls_token(token, entry_uuid)
    from krevon import web_hls
    sess = web_hls.get_registry().get(tid)
    if sess is None:
        raise HTTPException(status_code=404, detail="no active stream session")
    if not os.path.isfile(sess.master_path):
        try:
            sess.write_playlist()
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500,
                                detail=f"Couldn't write master playlist: {e}")
    sess.touch()
    return FileResponse(sess.master_path,
                        media_type="application/vnd.apple.mpegurl")


@router.get("/entries/{entry_uuid}/hls/{token}/q/{quality}/playlist.m3u8")
def hls_quality_playlist(entry_uuid: str, quality: str, token: str):
    """Per-quality media playlist. One entry per HLS variant; same
    segment count + durations across rungs, only the bytes differ."""
    _parsed, tid = _verify_hls_token(token, entry_uuid)
    from krevon import web_hls
    sess = web_hls.get_registry().get(tid)
    if sess is None:
        raise HTTPException(status_code=404, detail="no active stream session")
    if sess.find_quality(quality) is None:
        raise HTTPException(status_code=404,
                            detail=f"unknown quality {quality!r}")
    path = os.path.join(sess.output_dir, "q", quality, "playlist.m3u8")
    if not os.path.isfile(path):
        try:
            sess.write_playlist()
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500,
                                detail=f"Couldn't write quality playlist: {e}")
    if not os.path.isfile(path):
        raise HTTPException(status_code=404,
                            detail="quality playlist missing after regen")
    sess.touch()
    return FileResponse(path, media_type="application/vnd.apple.mpegurl")


@router.get("/entries/{entry_uuid}/hls/{token}/q/{quality}/{segment_name}")
async def hls_quality_segment(entry_uuid: str, quality: str,
                              token: str, segment_name: str):
    """Per-quality HLS .ts segment, encoded JIT if cold — on the
    segment pool, never the server's shared workers (web_hls.
    run_segment_work)."""
    from krevon import web_hls
    return await web_hls.run_segment_work(
        _hls_quality_segment, entry_uuid, quality, token, segment_name)


def _hls_quality_segment(entry_uuid: str, quality: str,
                         token: str, segment_name: str):
    _parsed, tid = _verify_hls_token(token, entry_uuid)
    from krevon import web_hls
    if not segment_name.endswith(".ts"):
        raise HTTPException(status_code=404, detail="not a segment")
    base = os.path.basename(segment_name)
    if base != segment_name or "/" in segment_name or ".." in segment_name:
        raise HTTPException(status_code=400, detail="bad segment path")
    if not base.startswith("seg_") or not base.endswith(".ts"):
        raise HTTPException(status_code=400, detail="bad segment name")
    try:
        idx = int(base[len("seg_"):-len(".ts")])
    except ValueError:
        raise HTTPException(status_code=400, detail="bad segment index")
    sess = web_hls.get_registry().get(tid)
    if sess is None:
        raise HTTPException(status_code=404, detail="no active stream session")
    sess.touch()
    try:
        path = sess.segment_path(quality, idx)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))
    # Eagerly warm the next few segments so the player never blocks on a
    # cold encode. Non-blocking — schedules background jobs and returns.
    # Best-effort: prefetch must never break serving the segment we already
    # have in hand, so swallow any error from the scheduling path.
    try:
        sess.prefetch_ahead(quality, idx)
    except Exception:  # noqa: BLE001
        logging.getLogger("Krevon.web_hls").debug(
            "prefetch_ahead scheduling failed for %s seg %d", quality, idx,
            exc_info=True,
        )
    return FileResponse(path, media_type="video/mp2t")


@router.get("/entries/{entry_uuid}/hls/{token}/subs/{track_idx}/playlist.m3u8")
def hls_subs_playlist(entry_uuid: str, token: str, track_idx: int):
    """Subtitle media playlist for one track — single segment covering
    the whole timeline, pointing at subs.vtt."""
    _parsed, tid = _verify_hls_token(token, entry_uuid)
    from krevon import web_hls
    sess = web_hls.get_registry().get(tid)
    if sess is None:
        raise HTTPException(status_code=404, detail="no active stream session")
    path = os.path.join(sess.output_dir, "subs", str(int(track_idx)),
                        "playlist.m3u8")
    if not os.path.isfile(path):
        # Maybe the work dir got wiped — regen everything from session
        # state and try again.
        try:
            sess.write_playlist()
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500,
                                detail=f"Couldn't write subtitle playlist: {e}")
    if not os.path.isfile(path):
        raise HTTPException(status_code=404,
                            detail="subtitle track not found")
    sess.touch()
    return FileResponse(path, media_type="application/vnd.apple.mpegurl")


@router.get("/entries/{entry_uuid}/hls/{token}/subs/{track_idx}/subs.vtt")
def hls_subs_vtt(entry_uuid: str, token: str, track_idx: int):
    """Per-track WebVTT, extracted JIT on first fetch and cached on
    disk for the session's lifetime."""
    _parsed, tid = _verify_hls_token(token, entry_uuid)
    from krevon import web_hls
    sess = web_hls.get_registry().get(tid)
    if sess is None:
        raise HTTPException(status_code=404, detail="no active stream session")
    sess.touch()
    try:
        path = sess.subtitle_vtt_path(int(track_idx))
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))
    return FileResponse(path, media_type="text/vtt")


@router.post("/entries/{entry_uuid}/hls/{token}/stop")
def hls_stop(entry_uuid: str, token: str) -> Dict[str, Any]:
    """Browser signals end-of-session (tab close / video ended) so we
    can wipe the session work dir promptly instead of waiting on the
    idle reaper."""
    _parsed, tid = _verify_hls_token(token, entry_uuid)
    from krevon import web_hls
    try:
        web_hls.get_registry().release(tid, reason="explicit_stop")
    except Exception:
        pass
    return {"ok": True}
