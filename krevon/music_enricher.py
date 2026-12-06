"""MusicBrainz + Cover Art Archive enricher for the music library.

Parallels krevon/metadata/enricher.py (TMDB enrichment for TV shows),
scoped down to "fill in missing album art" for now. Extra fields
(canonical artist/album names, genre, release year) can pile on in
later passes without rewriting the plumbing.

Usage — per-artist button on music_artist.html:

    from krevon.music_enricher import enrich_artist
    summary = enrich_artist("Orchestral Manoeuvres in the Dark")
    # -> {examined, fetched_art, skipped, errors}

Respects MusicBrainz's 1 req/sec rate limit for anonymous clients.
Results cached on disk under runtime/musicbrainz_cache/ so re-runs
for the same artist don't re-hit the API unless the cache is stale.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from typing import Any, Dict, List, Optional

try:
    import requests
except ImportError:
    requests = None  # type: ignore

# Force IPv4 for all HTTP here. musicbrainz.org / coverartarchive.org
# resolve to IPv6-ONLY on the prod deployment, and that network has
# no working IPv6 egress — so every TLS handshake to MB/CAA was
# reset (UNEXPECTED_EOF) while IPv4 hosts (TMDB, OpenSubtitles,
# archive.org) worked fine. Pinning urllib3's address family to
# AF_INET makes requests use the A record. Harmless elsewhere —
# this whole deployment already talks IPv4. (Symptom: no MusicBrainz
# match for any album, 2026-05-17.)
try:
    import socket as _socket
    import urllib3.util.connection as _u3conn
    _u3conn.allowed_gai_family = lambda: _socket.AF_INET
except Exception:  # noqa: BLE001
    pass

from krevon.library_io import LibraryIO

_log = logging.getLogger("Krevon.music_enricher")

_MB_BASE = "https://musicbrainz.org/ws/2"
_CAA_BASE = "https://coverartarchive.org"
from krevon import USER_AGENT as _UA  # noqa: E402
_RATE_LIMIT_SECONDS = 1.1  # MusicBrainz says 1 req/sec — add a small buffer
_CACHE_DIR = os.path.join("runtime", "musicbrainz_cache")
_ART_DIR = os.path.join("runtime", "music_art")

# Last request timestamp + a lock. The lock is held ACROSS the
# sleep so concurrent enrich calls (e.g. multiple artists enriched
# at once) are strictly serialized — without it, two threads read
# the same stale _last_req, both pass the gap check, and burst past
# MusicBrainz's 1 req/sec, which gets the whole IP firewalled.
_last_req: float = 0.0
_rate_lock = threading.Lock()


def _throttle() -> None:
    global _last_req
    with _rate_lock:
        gap = time.monotonic() - _last_req
        if gap < _RATE_LIMIT_SECONDS:
            time.sleep(_RATE_LIMIT_SECONDS - gap)
        _last_req = time.monotonic()


def _cache_path(key: str) -> str:
    os.makedirs(_CACHE_DIR, exist_ok=True)
    h = hashlib.sha1(key.encode("utf-8")).hexdigest()
    return os.path.join(_CACHE_DIR, h + ".json")


def _cached_get_json(key: str, url: str, *, params: Optional[Dict[str, Any]] = None,
                    max_age_days: int = 30) -> Optional[Dict[str, Any]]:
    """GET a MusicBrainz JSON resource with a persistent on-disk cache.
    Returns the parsed body or None on failure (network, 404, malformed)."""
    if requests is None:
        return None
    cp = _cache_path(key)
    if os.path.exists(cp):
        age_days = (time.time() - os.path.getmtime(cp)) / 86400.0
        if age_days < max_age_days:
            try:
                with open(cp, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass  # treat cache read error as a cache miss

    _throttle()
    try:
        resp = requests.get(url, params=params or {},
                            headers={"User-Agent": _UA, "Accept": "application/json"},
                            timeout=15)
    except Exception as e:
        # MB read-timeouts from the NAS are routine + handled (best-effort
        # fallback source; caller degrades gracefully + retries later).
        # debug, not warning — it's expected noise, not actionable.
        _log.debug("MusicBrainz GET %s failed: %s", url, e)
        return None
    if resp.status_code == 404:
        # Cache the 404 too so we don't keep hammering — as an empty dict
        # with a sentinel so callers can distinguish vs. network failure.
        try:
            with open(cp, "w", encoding="utf-8", newline="\n") as f:
                json.dump({"_not_found": True, "_cached_at": time.time()}, f)
        except Exception:
            pass
        return None
    if not resp.ok:
        # 5xx/429/etc — transient + handled; best-effort fallback source.
        _log.debug("MusicBrainz %s returned %s", url, resp.status_code)
        return None
    try:
        data = resp.json()
    except Exception as e:
        _log.debug("MusicBrainz %s returned non-JSON: %s", url, e)
        return None
    try:
        with open(cp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f)
    except Exception as e:
        _log.debug("Could not write MB cache %s: %s", cp, e)
    return data


def _search_artist(name: str) -> Optional[str]:
    """Return the most likely MBID for an artist name, or None."""
    key = f"artist:search:{name.lower()}"
    data = _cached_get_json(key, f"{_MB_BASE}/artist",
                            params={"query": f'artist:"{name}"', "fmt": "json", "limit": 5})
    if not data:
        return None
    artists = data.get("artists") or []
    if not artists:
        return None
    # Sort by MusicBrainz's own score (descending), take the top hit.
    artists.sort(key=lambda a: int(a.get("score", 0)), reverse=True)
    return artists[0].get("id")


def _search_release(artist_mbid: str, album_name: str) -> Optional[str]:
    """Return the most likely release MBID for a given artist+album."""
    key = f"release:search:{artist_mbid}:{album_name.lower()}"
    query = f'arid:{artist_mbid} AND release:"{album_name}"'
    data = _cached_get_json(key, f"{_MB_BASE}/release",
                            params={"query": query, "fmt": "json", "limit": 5})
    if not data:
        return None
    releases = data.get("releases") or []
    if not releases:
        return None
    # Prefer official releases over bootlegs etc.
    releases.sort(
        key=lambda r: (
            0 if (r.get("status") or "").lower() == "official" else 1,
            -int(r.get("score", 0)),
        )
    )
    return releases[0].get("id")


def _download_front_cover(release_mbid: str) -> Optional[bytes]:
    """Fetch the front cover image bytes from the Cover Art Archive.
    Returns None when the release has no front cover available."""
    if requests is None:
        return None
    url = f"{_CAA_BASE}/release/{release_mbid}/front"
    _throttle()
    try:
        resp = requests.get(url, headers={"User-Agent": _UA},
                            timeout=30, allow_redirects=True)
        if resp.ok and resp.content:
            return resp.content
        if resp.status_code != 404:
            _log.warning("Cover Art Archive %s returned %s",
                         url, resp.status_code)
    except Exception as e:
        # CAA is commonly unreachable on this deployment (ISP block
        # of coverartarchive.org). Don't give up — fall through to
        # the archive.org mirror, which stays reachable.
        _log.warning("Cover Art Archive GET %s failed: %s — "
                     "trying archive.org mirror", url, e)
    # Fallback: CAA content is mirrored on archive.org as item
    # `mbid-<release>`. archive.org stays reachable even when
    # coverartarchive.org is blocked/unresponsive, so resolve the
    # cover via its metadata API + direct download.
    return _download_cover_via_archive_org(release_mbid)


def _download_cover_via_archive_org(release_mbid: str) -> Optional[bytes]:
    if requests is None:
        return None
    item = f"mbid-{release_mbid}"
    try:
        meta = requests.get(f"https://archive.org/metadata/{item}",
                            headers={"User-Agent": _UA}, timeout=30)
        if not meta.ok:
            return None
        files = (meta.json() or {}).get("files") or []
    except Exception as e:  # noqa: BLE001
        _log.warning("archive.org metadata %s failed: %s", item, e)
        return None
    # Prefer the full original image (mbid-<id>-<n>.jpg/png), not the
    # __ia_thumb / _thumb* derivatives.
    names = [f.get("name", "") for f in files]
    full = [n for n in names
            if n.lower().endswith((".jpg", ".png"))
            and "_thumb" not in n and "__ia_thumb" not in n
            and "_itemimage" not in n]
    pick = (full or [n for n in names
                     if n.lower().endswith((".jpg", ".png"))
                     and "__ia_thumb" not in n])
    if not pick:
        return None
    try:
        from urllib.parse import quote as _q
        dl = requests.get(
            f"https://archive.org/download/{item}/{_q(pick[0])}",
            headers={"User-Agent": _UA}, timeout=30)
        if dl.ok and dl.content:
            return dl.content
    except Exception as e:  # noqa: BLE001
        _log.warning("archive.org download %s failed: %s", item, e)
    return None


def _art_filename_for_realpath(realpath: str) -> str:
    """Mirror library_scanner._resolve_music_meta's convention so
    enricher-written art files can coexist with scanner-written ones."""
    h = hashlib.sha1(os.path.realpath(realpath).encode("utf-8")).hexdigest()
    return os.path.join(_ART_DIR, f"{h}.jpg")


def _save_art_bytes(realpath: str, data: bytes) -> str:
    os.makedirs(_ART_DIR, exist_ok=True)
    path = _art_filename_for_realpath(realpath)
    with open(path, "wb") as f:
        f.write(data)
    # URL the overlay/browse page uses to fetch the image.
    return f"/runtime/music_art/{os.path.basename(path)}"


def _sniff_image_ext(data: bytes) -> str:
    """Pick the right extension from the bytes' magic signature. mpv's
    cover-art-auto matches by extension (cover.jpg / cover.png / etc.),
    so writing a PNG as cover.jpg would actually still work because
    mpv probes by content — but matching extension to content keeps
    other tools (Plex, Kodi) happy too."""
    if len(data) >= 4 and data[:4] == b"\x89PNG":
        return "png"
    if len(data) >= 6 and data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if len(data) >= 12 and data[0:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    # Fall through to jpg — JPEG's magic is FF D8 FF and anything else
    # we haven't seen in the wild from Cover Art Archive.
    return "jpg"


def _write_album_cover_sibling(album_dir: str, data: bytes) -> Optional[str]:
    """Write the album cover as `cover.<ext>` next to the audio files
    so mpv's default `cover-art-auto=exact` picks it up automatically
    on every player (no per-file work, no sync needed — the music
    library is already shared via NFS). Returns the written path on
    success, None on failure (permission, missing dir, etc.)."""
    if not album_dir or not os.path.isdir(album_dir):
        return None
    ext = _sniff_image_ext(data)
    target = os.path.join(album_dir, f"cover.{ext}")
    try:
        # Atomic write via tmp + rename so a mid-write crash can't
        # leave a half-downloaded cover behind.
        tmp = target + ".tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, target)
        # Clean up any stale cover.* with a different extension so we
        # don't have mpv picking the wrong one after a PNG→JPG swap.
        for other in ("jpg", "jpeg", "png", "gif", "webp", "bmp"):
            if other == ext:
                continue
            stale = os.path.join(album_dir, f"cover.{other}")
            if os.path.exists(stale):
                try:
                    os.remove(stale)
                except Exception:
                    pass
        return target
    except Exception as e:
        _log.warning("could not write album cover to %s: %s", target, e)
        return None


def enrich_artist(artist_name: str, *, force: bool = True) -> Dict[str, Any]:
    """Fetch album art for every track under `artist_name` from the
    Cover Art Archive and stamp it onto each row's image_url.

    Default behavior is to ALWAYS refetch — scanner-extracted embedded
    art is treated as a rough first pass, and Cover Art Archive is
    the preferred source because the images are higher-resolution,
    uniform per-album, and selectable as front/back/booklet. A
    manual override lives in `poster_override_url` and beats image_url
    at display time, so this pass never clobbers a user's explicit
    choice.

    `force` is kept as a parameter for future use (e.g. an admin
    toggle to preserve existing image_url values) but defaults to
    True to match the refetch-always-replaces intent.
    """
    summary: Dict[str, Any] = {
        "artist": artist_name,
        "examined_albums": 0,
        "fetched_art": 0,
        "skipped_no_match": 0,
        "errors": [],
    }
    if requests is None:
        summary["errors"].append("requests library not installed")
        return summary

    io = LibraryIO()
    detail = io.get_artist_detail(artist_name)
    if detail is None:
        summary["errors"].append(f"no library rows for '{artist_name}'")
        return summary

    # Honor a pinned MBID (admin override) before falling back to a
    # name-based search. Same pattern as the TV enricher's
    # tmdb_show_id precedence.
    mbid = detail.get("musicbrainz_artist_id") or _search_artist(artist_name)
    if not mbid:
        summary["skipped_no_match"] += len(detail.get("albums") or [])
        summary["errors"].append(f"no MusicBrainz match for artist '{artist_name}'")
        return summary
    summary["musicbrainz_artist_id"] = mbid

    for album in (detail.get("albums") or []):
        summary["examined_albums"] += 1
        album_name = album.get("album") or ""
        if album_name == "(Singles)":
            # No canonical "release" to look up — skip for now. Future
            # pass could search each track individually.
            summary["skipped_no_match"] += 1
            continue

        tracks_needing_art = list(album.get("tracks") or [])
        if not tracks_needing_art:
            continue

        # Admin override beats the Lucene-based album search. Same
        # precedence as musicbrainz_artist_id for the artist: a pinned
        # value is a user-declared source of truth.
        pinned_release = album.get("musicbrainz_release_id")
        if pinned_release:
            release_mbid = pinned_release
        else:
            release_mbid = _search_release(mbid, album_name)
        if not release_mbid:
            summary["skipped_no_match"] += 1
            continue

        art_bytes = _download_front_cover(release_mbid)
        if not art_bytes:
            summary["skipped_no_match"] += 1
            continue

        # Drop a `cover.<ext>` next to the audio files on the NAS so
        # mpv (on any player) auto-discovers it via cover-art-auto.
        # Derived from any track's realpath — every track in an album
        # lives in the same folder by convention, so one write covers
        # the whole album. Non-fatal if the write fails (read-only
        # mount, missing folder): we still write runtime/music_art/
        # for the web UI below.
        sibling_written: Optional[str] = None
        for track in tracks_needing_art:
            rp = track.get("realpath")
            if not rp:
                continue
            album_dir = os.path.dirname(rp)
            sibling_written = _write_album_cover_sibling(album_dir, art_bytes)
            if sibling_written:
                summary.setdefault("album_covers_written", []).append(sibling_written)
            break  # one write per album is enough

        # Write the same art for every track on this album — each
        # library row gets its own filename (realpath-hashed) so we
        # write once per track. Cheap: the bytes are in RAM already.
        for track in tracks_needing_art:
            rp = track.get("realpath")
            if not rp:
                continue
            try:
                url = _save_art_bytes(rp, art_bytes)
                io.update_row_image_url(rp, url)
                summary["fetched_art"] += 1
            except Exception as e:
                summary["errors"].append(f"write art {rp}: {e}")

    return summary
