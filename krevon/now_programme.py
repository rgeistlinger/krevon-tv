"""What a TV is showing, as a viewer would say it (2026-12-05).

The remote and the server's Home page read a TV's /player/status. On a
scheduled channel that used to carry the file playing right now, so a
commercial break showed "2002 Carrie NBC Promos.mp4"; and an episode
picked on the TV Shows channel showed only "TV Shows". Wanted: "it should
just show the show/movie that is playing right now."

So the status carries the PROGRAMME: the block's feature (the show and
episode, or the movie) for everything that airs in that block, its
commercials and bumps included, and the episode itself for TV Shows.
Looked up in this box's copy of the library.
"""
from __future__ import annotations

import logging
import ntpath
import os
import posixpath
import re
import threading
import time
from typing import Any, Dict, List, Optional

_log = logging.getLogger("Krevon.now_programme")

_FEATURE = ("feature", None, "")
_cache: Dict[str, Any] = {}          # key -> (time, info)
_cache_lock = threading.Lock()
_CACHE_MAX = 512
# A TV may look an episode up before its library copy has it, and a title
# can change: a miss is asked again after a minute, an answer after ten
# (review 2026-12-05: a miss stayed until a restart).
_MISS_TTL = 60.0
_HIT_TTL = 600.0


def _row(where: str, value: str) -> Optional[Dict[str, Any]]:
    import sqlite3
    from krevon import db_util
    from krevon.library_io import LibraryIO
    with db_util.connect_db(LibraryIO().db_path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT category, title, show_title, season_number, "
            "       episode_number, episode_title, release_year, realpath "
            f"  FROM library_entries WHERE {where} = ? LIMIT 1",
            (value,)).fetchone()
    return dict(row) if row else None


def _describe(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not row:
        return None
    if row.get("category") == "shows" or row.get("show_title"):
        # Without a TMDB key the library has no show title or numbers
        # (2026-12-05: the remote named the show after its episode). The
        # folder and file name still have them.
        show = row.get("show_title") or _show_folder(row.get("realpath"))
        if not show:
            return None
        out: Dict[str, Any] = {"show_title": show}
        for k in ("season_number", "episode_number", "episode_title"):
            if row.get(k) not in (None, ""):
                out[k] = row[k]
        if "episode_number" not in out:
            m = _SXXEYY.search(_paths(row.get("realpath")).basename(row.get("realpath") or ""))
            if m:
                out["season_number"], out["episode_number"] = int(m.group(1)), int(m.group(2))
        if "episode_title" not in out and row.get("title") and row["title"] != show:
            out["episode_title"] = row["title"]
        return out
    if row.get("category") == "movies" and row.get("title"):
        return {"show_title": row["title"], "is_movie": True}
    return None          # a commercial, bump or other filler is no programme


_SXXEYY = re.compile(r"[Ss](\d{1,2})[ ._-]?[Ee](\d{1,3})")
_SEASON_DIR = re.compile(r"^(season|series|s)[ ._-]*\d+$|^specials$", re.I)


def _paths(realpath):
    """Path rules for the SERVER's paths: a Windows server's library has
    C:\\… paths, which a Linux TV's os.path can't split (review 2026-12-05)."""
    p = str(realpath or "")
    return ntpath if ("\\" in p or re.match(r"^[A-Za-z]:", p)) else posixpath


def _show_folder(realpath) -> str:
    """The show's folder: the file's folder, or the one above a
    "Season 01" folder."""
    if not realpath:
        return ""
    pm = _paths(realpath)
    parent = pm.dirname(str(realpath))
    name = pm.basename(parent)
    if _SEASON_DIR.match(name):
        name = pm.basename(pm.dirname(parent))
    return name


def _lookup(where: str, value: str) -> Optional[Dict[str, Any]]:
    key = f"{where}:{value}"
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
        if hit is not None and now - hit[0] < (_HIT_TTL if hit[1] else _MISS_TTL):
            return hit[1]
    try:
        info = _describe(_row(where, value))
    except Exception as e:  # noqa: BLE001 — no library copy: stay quiet
        _log.debug("programme lookup %s failed: %s", key, e)
        return None
    with _cache_lock:
        if len(_cache) >= _CACHE_MAX:
            _cache.clear()
        _cache[key] = (now, info)
    return info


def for_path(path: Optional[str]) -> Optional[Dict[str, Any]]:
    """The show/episode or movie a library file is: by its real path
    (/app/media/…), its library path (media/…) or a stream URL."""
    if not path:
        return None
    p = str(path)
    if "/media/stream/" in p:
        from urllib.parse import unquote
        p = unquote(p.split("/media/stream/", 1)[1])
    info = _lookup("realpath", p)
    if info is None:
        rel = p[len("/app/"):] if p.startswith("/app/") else p.lstrip("/")
        info = _lookup("path", rel)
    return info


def for_uuid(entry_uuid: Optional[str]) -> Optional[Dict[str, Any]]:
    """The same, by library uuid (TV Shows on-demand episodes)."""
    return _lookup("uuid", str(entry_uuid)) if entry_uuid else None


def for_plan(plan: List[Any], index: int) -> Optional[Dict[str, Any]]:
    """The programme entry `index` of a block's plan belongs to: the
    nearest feature at or before it (a break inside or after the show),
    else the first feature after it (a break before the show starts)."""
    if not plan:
        return None
    index = max(0, min(index, len(plan) - 1))
    order = list(range(index, -1, -1)) + list(range(index + 1, len(plan)))
    for i in order:
        e = plan[i]
        if getattr(e, "content_type", "feature") in _FEATURE and getattr(e, "path", None):
            info = for_path(e.path)
            if info:
                return info
    return None


def status_fields(info: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Keyword fields for the status socket: the programme as the title,
    plus show / SxxEyy / episode title."""
    if not info:
        return {}
    out = {"title": info["show_title"], "show_title": info["show_title"]}
    for k in ("episode_title", "season_number", "episode_number"):
        if info.get(k) not in (None, ""):
            out[k] = info[k]
    return out


def _reset_for_tests() -> None:
    with _cache_lock:
        _cache.clear()
