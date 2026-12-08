"""HTTP API for the universal library (Programming Overlay v1.5).

v1.5 endpoints (this file)
--------------------------

  Library data
    GET    /library/entries                    list (?content_type=, paginated)
    GET    /library/entries/by-tag/{tag}       all entries for a derived tag
    GET    /library/entries/by-realpath        ?realpath=... single lookup
    GET    /library/search                     ?query=... (?content_type=)
    GET    /library/stats                      summary counts

  Library scan
    POST   /library/rebuild                    walk roots + populate

All write endpoints are gated by the existing role guard
(`require_master`). Reads stay open so player-side debug pages can
poke around.

Mac/Linux players can proxy /library/* reads to master via the
existing _master_proxy helper if/when player-side surfaces want
library data — same pattern as PPV proxying.
"""

from __future__ import annotations

import logging
from typing import Optional
from urllib.parse import quote as _url_quote

from fastapi import APIRouter, Depends, HTTPException, Request
from krevon.auth import require_admin

from krevon.server.api.role_guard import require_master, is_player
from krevon.server.api._adult_tag_filter import caller_has_adult_access
from krevon.library_io import LibraryIO


_ADULT_CATEGORY = "adult"


def _has_media_secret(request) -> bool:
    """True iff the request carries a valid X-Krevon-Media-Auth (the
    shared media-access secret player boxes use to stream). Same
    constant-time compare as media._verify_stream_auth. A bearer of
    this secret can already stream every file the listing returns, so
    it's sufficient authorization for the directory-listing primitive
    without being the broad portal `library.adult.manage` capability."""
    import hmac
    try:
        from krevon.secrets_store import get_media_access_secret
        provided = request.headers.get("X-Krevon-Media-Auth")
        if not provided:
            return False
        return hmac.compare_digest(str(provided),
                                   str(get_media_access_secret()))
    except Exception:  # noqa: BLE001
        return False


router = APIRouter(prefix="/library", tags=["library"])
_log = logging.getLogger("Krevon.library_api")


# --------------------------------------------------------------------
# Library entries — read endpoints
# --------------------------------------------------------------------


@router.get("/entries")
def list_entries(request: Request,
                 content_type: str = None, category: str = None,
                 limit: int = 1000, offset: int = 0):
    """List library entries, optionally filtered by content_type
    ('feature' | 'commercial' | 'bump') AND/OR category
    ('shows' | 'movies' | 'commercials' | 'bumps' | 'specials').
    Pagination via limit/offset (default cap 1000 — pass limit=0
    explicitly for no cap if you really want every row).

    The cap protects against accidental N-megabyte JSON responses
    on a large library; library_io callers internally still pass
    limit=0 directly when they want everything.

    Adult-content gating (§13.7): adult-category rows are stripped
    unless caller has adult access; `category=adult` from a
    non-permitted caller returns an empty list."""
    has_access = caller_has_adult_access(request)
    if category == _ADULT_CATEGORY and not has_access:
        return {"count": 0, "entries": []}
    rows = LibraryIO().list_entries(content_type=content_type,
                                    category=category,
                                    limit=limit, offset=offset)
    if not has_access:
        rows = [e for e in rows if e.get("category") != _ADULT_CATEGORY]
    return {"count": len(rows), "entries": rows}


@router.get("/entries/by-tag/{tag}")
def entries_by_tag(tag: str, request: Request):
    """All library entries whose derived_tag matches (e.g. all
    Golden_Girls episodes). Used by the picker integration in M2 +
    by Programming UI tag-detail views.

    Adult-content gating (§13.7): if every match is adult-category
    and caller lacks access, returns empty (no existence leak —
    looks like a tag with no content). Mixed pools have the adult
    items stripped."""
    has_access = caller_has_adult_access(request)
    rows = LibraryIO().get_entries_by_tag(tag)
    if not has_access:
        rows = [e for e in rows if e.get("category") != _ADULT_CATEGORY]
    return {"tag": tag, "count": len(rows), "entries": rows}


@router.get("/entries/by-realpath")
def entry_by_realpath(realpath: str, request: Request):
    """Lookup a single library entry by its absolute realpath.

    Adult-content §13.7 gating: if the matched row is in the adult
    silo and the caller lacks PIN access, return 404 instead of the
    row (no existence leak — looks identical to "no entry for that
    realpath"). Missed by the original §13.7 sweep — fixed
    2026-05-13 per code review.
    """
    row = LibraryIO().get_entry_by_realpath(realpath)
    if row is None:
        raise HTTPException(status_code=404, detail=f"No library entry for realpath {realpath!r}")
    if row.get("category") == _ADULT_CATEGORY and not caller_has_adult_access(request):
        # Existence-leak-safe: same 404 a missing realpath gets.
        raise HTTPException(status_code=404, detail=f"No library entry for realpath {realpath!r}")
    return row


@router.get("/entries/{entry_uuid}/segments")
def entry_media_segments(entry_uuid: str):
    """Intro/credits markers for one library entry (chromaprint
    detection — backlog/media_segments_and_local_ai.md Phase 1).
    Players read these for skip-intro and the credits-timed Up Next
    card. Empty list = nothing detected (or not scanned yet)."""
    from krevon.db_util import connect_db
    from krevon.media_segments import segments_for_path
    io = LibraryIO()
    with connect_db(io.db_path) as conn:
        row = conn.execute(
            "SELECT realpath FROM library_entries WHERE uuid = ?",
            (entry_uuid,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="No such entry")
    return {"uuid": entry_uuid, "segments": segments_for_path(row[0])}


@router.get("/entries/{entry_uuid}/playback-entry")
def entry_for_playback(entry_uuid: str, request: Request):
    """What a player needs to play one entry: its media path and length.
    Players look entries up in their own synced copy of the library,
    which refreshes hourly — an episode filed since then 404'd on the TV
    while the portal played it (2026-11-21, The Kitchen S01E01 on a
    Mac player). They ask here when their copy doesn't have it yet."""
    from krevon.db_util import connect_db
    io = LibraryIO()
    with connect_db(io.db_path) as conn:
        row = conn.execute(
            "SELECT uuid, path, realpath, duration, derived_tag, category "
            "FROM library_entries WHERE uuid = ?", (entry_uuid,)).fetchone()
    if not row or (row[5] == _ADULT_CATEGORY
                   and not caller_has_adult_access(request)):
        raise HTTPException(status_code=404, detail="No such entry")
    return {"uuid": row[0], "path": row[1], "realpath": row[2],
            "duration": row[3], "derived_tag": row[4], "category": row[5]}


@router.get("/entries/by-content-dir")
def entries_by_content_dir(path: str, request: Request):
    """List media files under the given absolute directory path.

    Used by loop stations (and any future directory-scoped consumers)
    to enumerate the content their station config points at,
    regardless of category. Returns rows shaped like library_entries
    rows (realpath, path, title) so existing client code that consumes
    library_entries shapes works unchanged.

    Adult-content §13.7 gating (added 2026-05-13 per code review):
    rows whose `category == "adult"` are stripped from the output
    when the caller lacks PIN access. The original docstring assumed
    "the path itself is the access control here" — but the endpoint
    takes the path from a query string, not from a station-config
    lookup, so an unauthenticated caller could enumerate adult media
    by passing the right path. Filter defensively.

    Lookup strategy:
      1. If any library_entries rows match (realpath LIKE 'path/%')
         return them — preserves existing-shape rows with TMDB
         metadata, durations, etc.
      2. Otherwise, walk the filesystem directly. Loop stations
         frequently point at folders OUTSIDE library_roots (e.g. an
         "other/punk videos" folder the user dropped in for one
         channel). Those files don't have library_entries rows and
         shouldn't need one — this endpoint is the directory-listing
         primitive, not a library query.

    Bypasses the default adult-category exclusion that other listing
    endpoints apply: the path itself is the access control here. A
    loop station's `content_dir` is set in its config (only by the
    admin via the gated adult page or the regular Stations admin),
    so the file list under that path is implicitly authorized for
    whatever client tunes to that channel.

    Only a folder inside one of the library roots or a station's own
    configured content_dir is listed (after symlinks, by this OS's path
    rules, so D:\\Media\\Loops works on a Windows server); any other
    folder is 403. A folder inside the adult library root lists nothing
    for a caller without adult access, before anything is read.

    Query: path=/absolute/path
    """
    from krevon.media_path import _strip_sep
    p = _strip_sep((path or "").strip())
    if not p:
        raise HTTPException(status_code=400, detail="path is required")
    real_dir = _approved_listing_dir(p)
    if real_dir is None:
        raise HTTPException(status_code=403,
                            detail="Not a library or station folder")
    adult_ok = caller_has_adult_access(request) or _has_media_secret(request)
    if not adult_ok and _inside_adult_root(real_dir):
        return {"path": p, "count": 0, "entries": []}
    from krevon.db_util import connect_db
    import os
    import sqlite3
    io = LibraryIO()
    # Match either an exact-equal realpath OR a prefix match — this
    # endpoint lists CONTENTS of the directory, but realpath is per
    # file, so a directory itself wouldn't match exact-equal anyway.
    # Filter LIKE 'path<sep>%' to scope to descendants, for the folder
    # as asked and as found through its symlinks.
    likes = []
    for folder in dict.fromkeys((p, _strip_sep(real_dir))):
        for sep in dict.fromkeys(("/", os.sep)):
            likes.append(_like_escape(folder.rstrip("/\\")) + _like_escape(sep) + "%")
    where = " OR ".join("realpath LIKE ? ESCAPE '!'" for _ in likes)
    with connect_db(io.db_path) as connection:
        connection.row_factory = sqlite3.Row
        cursor = connection.cursor()
        cursor.execute(
            f"SELECT * FROM library_entries WHERE {where} ORDER BY title",
            tuple(likes),
        )
        rows = [dict(r) for r in cursor.fetchall()]
        cursor.close()

    # Fallback: walk the filesystem if the library has no rows for
    # this path. Loop stations often live outside library_roots.
    if not rows:
        rows = _filesystem_listing(p)

    # §13.7 adult-content strip. Filesystem-fallback rows never carry
    # a `category` so they pass through; library-backed rows in the
    # adult silo get filtered for callers without PIN access.
    #
    # A valid X-Krevon-Media-Auth secret ALSO authorizes the listing:
    # that secret already lets the caller stream every one of these
    # files via /media/stream, so withholding the *names* of files it
    # can already fetch is pointless — and it broke adult loop
    # stations on every player box (the player's listing fetch isn't
    # a portal session and carries no X-Adult-Token, so the 2026-05-13
    # strip emptied the playlist → "no playable files"). Random web
    # clients don't have the media secret, so the enumeration concern
    # the strip was added for still holds for them.
    if not (caller_has_adult_access(request)
            or _has_media_secret(request)):
        rows = [r for r in rows if r.get("category") != _ADULT_CATEGORY]

    return {"path": p, "count": len(rows), "entries": rows}


def _like_escape(text: str) -> str:
    """`text` for a LIKE pattern with ESCAPE '!': its own % and _ match
    only themselves."""
    return text.replace("!", "!!").replace("%", "!%").replace("_", "!_")


def _listing_roots() -> list:
    """The folders /library/entries/by-content-dir may list: every
    library root and every station's configured content_dir."""
    roots = []
    try:
        from krevon.station_manager import StationManager
        sm = StationManager()
        conf_roots = (sm.server_conf or {}).get("library_roots") or {}
        roots.extend(r for r in conf_roots.values() if isinstance(r, str) and r.strip())
        for station in (sm.stations or []):
            cd = station.get("content_dir") if isinstance(station, dict) else None
            if isinstance(cd, str) and cd.strip():
                roots.append(cd.strip())
    except Exception as e:  # noqa: BLE001
        _log.info("listing roots not available: %s", e)
    return roots


def _approved_listing_dir(path: str):
    """The real folder `path` names (symlinks followed, this OS's path
    rules) when it lies inside a library root or a station's content_dir;
    None otherwise."""
    import os
    from krevon.media_path import _under
    if not path or "\x00" in path or not os.path.isabs(path):
        return None
    try:
        real = os.path.realpath(path)
    except (OSError, ValueError):
        return None
    for root in _listing_roots():
        try:
            real_root = os.path.realpath(root)
        except (OSError, ValueError):
            continue
        if _under(real, real_root) is not None:
            return real
    return None


def _inside_adult_root(real_dir: str) -> bool:
    """Is the (real) folder inside library_roots.adult?"""
    import os
    from krevon.media_path import _under
    try:
        from krevon.station_manager import StationManager
        adult = ((StationManager().server_conf or {}).get("library_roots") or {}).get("adult")
    except Exception:  # noqa: BLE001
        adult = None
    if not isinstance(adult, str) or not adult.strip():
        return False
    try:
        return _under(real_dir, os.path.realpath(adult.strip())) is not None
    except (OSError, ValueError):
        return False


# Media file extensions we'll surface from the filesystem fallback.
# Same set the library scanner picks up + a few extras (avi, mov)
# common in user-supplied loop folders.
_LISTING_VIDEO_EXTS = (".mp4", ".mkv", ".webm", ".m4v", ".mov",
                       ".avi", ".mpg", ".mpeg", ".ts", ".3gp")
_LISTING_AUDIO_EXTS = (".mp3", ".m4a", ".flac", ".ogg", ".opus",
                       ".wav", ".aac")
_LISTING_ALL_EXTS = _LISTING_VIDEO_EXTS + _LISTING_AUDIO_EXTS


def _filesystem_listing(directory: str) -> list:
    """Walk ``directory`` and return library_entries-shaped dicts for
    every media file underneath it.

    The path is interpreted as a master-side absolute path. We don't
    chroot to library_roots — loop stations are explicitly the case
    where content sits outside those — but we DO refuse to follow
    symlinks (defense against a misconfigured station_conf pointing
    at a symlink farm).
    """
    import os as _os
    if not _os.path.isdir(directory):
        return []
    out: list[dict] = []
    real_root = _os.path.realpath(directory)
    for dirpath, dirnames, filenames in _os.walk(directory, followlinks=False):
        # Stay inside the configured directory tree even if a subdir
        # is itself a symlink that resolves elsewhere. realpath check
        # gives us defense-in-depth against accidental traversal.
        from krevon.media_path import _under
        if _under(_os.path.realpath(dirpath), real_root) is None:
            dirnames[:] = []
            continue
        for fname in filenames:
            if fname.startswith("."):
                continue
            ext = _os.path.splitext(fname)[1].lower()
            if ext not in _LISTING_ALL_EXTS:
                continue
            full = _os.path.join(dirpath, fname)
            try:
                rp = _os.path.realpath(full)
            except OSError:
                continue
            # /app/media/foo/bar.mp4 → media/foo/bar.mp4 — the canonical
            # path shape the rest of the code expects (resolve_library_path
            # turns it into a /media/stream URL), wherever the folder is.
            from krevon.media_path import to_library_path
            player_path = to_library_path(full)
            title = _os.path.splitext(fname)[0]
            out.append({
                "realpath": rp,
                "path": player_path,
                "title": title,
                # Fields below kept None so consumers that expect the
                # full library_entries shape don't KeyError. Loop
                # tuning only reads realpath + path + title.
                "duration": None,
                "derived_tag": None,
                "content_type": "feature",
                "media_type": "video" if ext in _LISTING_VIDEO_EXTS else "audio",
                "category": None,
                "image_url": None,
                "description": None,
                "release_year": None,
            })
    out.sort(key=lambda r: (r["title"] or "").lower())
    return out


@router.get("/search")
def search_entries(request: Request,
                   query: str, content_type: str = None,
                   category: str = None, limit: int = 100):
    """Substring search on title / path / derived_tag. Used by
    Programming UI Tag Assignments search (replacement for the
    /catalogs/search_all path that returned per-station duplicates).

    Optional `content_type` filter (feature/commercial/bump) for
    picker semantics. Optional `category` filter (shows/movies/
    commercials/bumps/specials) for finer presentation distinctions
    — TV vs Movies are both content_type=feature for the scheduler,
    but the UI usually wants to split them.

    Adult-category entries are stripped from the result set unless
    the caller has the `library.adult.manage` capability or sends a
    valid X-Adult-Token header (§13.7). If the caller passes
    `category=adult` but lacks access, the result is forced empty
    (rather than 401, to mirror the no-existence-leak behaviour of
    the tags API)."""
    if not query or not query.strip():
        return {"query": query, "count": 0, "entries": []}
    has_access = caller_has_adult_access(request)
    if category == _ADULT_CATEGORY and not has_access:
        return {"query": query, "count": 0, "entries": []}
    rows = LibraryIO().search_entries(query.strip(),
                                      content_type=content_type,
                                      category=category,
                                      limit=limit)
    if not has_access:
        rows = [e for e in rows if e.get("category") != _ADULT_CATEGORY]
    return {"query": query, "count": len(rows), "entries": rows}


@router.get("/commercial-pools")
def list_commercial_pools():
    """List the available commercial pools, derived from library_entries.

    A "pool" is the immediate-subdirectory name under library_roots.
    commercials, which the library scanner already stores as
    `derived_tag` for every commercial entry. Files at the root of
    the commercials directory (no subfolder) appear as the special
    pool 'default' and are implicitly included for every station —
    this endpoint surfaces them so the editor can show the count.

    Returns:
      {
        "pools": [
          {"name": "default", "count": 12, "is_root": true,
           "is_calendar_managed": false},
          {"name": "80s",     "count": 47, "is_root": false,
           "is_calendar_managed": false},
          {"name": "holidays", "count": 4, "is_root": false,
           "is_calendar_managed": true},
          ...
        ]
      }

    Pools are sorted alphabetically; "default" is forced first when
    present so the UI can render it as the always-on row at the top.

    `is_calendar_managed` is true if the pool is referenced by ANY
    Pool Calendar rule (enabled or not) — those pools are auto-
    injected by the calendar and should be hidden from per-station
    pool selection (otherwise users can double-add them).
    """
    from krevon.db_util import connect_db
    from krevon.commercial_era import OCCASIONS
    io = LibraryIO()
    rows: list[dict] = []
    with connect_db(io.db_path) as conn:
        cursor = conn.cursor()
        # Occasion pools (christmas, halloween, …) live in commercial_meta
        # since the Commercial Vault — the schedule files a tagged ad ONLY
        # under its occasion (catalog.commercial_pool_index), so it's
        # counted there and not in its folder. Every occasion is listed,
        # with 0 when nothing is tagged yet. Before this, only folders
        # counted and every calendar rule showed "pool missing"
        # (2026-10-11: commercials tagged halloween, yet the page said
        # halloween was missing).
        try:
            occ = dict(cursor.execute(
                "SELECT m.occasion, COUNT(*) FROM commercial_meta m JOIN "
                "library_entries le ON le.realpath = m.realpath WHERE "
                "le.content_type = 'commercial' AND m.occasion IS NOT NULL "
                "AND COALESCE(m.retired, 0) = 0 GROUP BY m.occasion").fetchall())
            occ_where = (" AND realpath NOT IN (SELECT realpath FROM "
                         "commercial_meta WHERE occasion IS NOT NULL)")
        except Exception:  # noqa: BLE001 — no commercial_meta yet
            occ, occ_where = {}, ""
        cursor.execute(
            "SELECT derived_tag, COUNT(*) AS c "
            "FROM library_entries "
            "WHERE content_type = 'commercial'" + occ_where +
            " GROUP BY derived_tag"
        )
        for row in cursor.fetchall():
            tag = row[0]
            count = row[1]
            if not tag:
                rows.append({"name": "default", "count": count, "is_root": True})
            elif tag not in occ:
                rows.append({"name": tag, "count": count, "is_root": False})
        for name in sorted(set(OCCASIONS) | set(occ)):
            rows.append({"name": name, "count": int(occ.get(name, 0)),
                         "is_root": False, "is_occasion": True})

    # Mark calendar-managed pools so the station editor can hide them
    # (they're auto-injected by Pool Calendar rules and shouldn't be
    # double-selectable per-station). A pool is "calendar-managed" iff
    # at least one rule references it — enabled or not. Disabling a
    # rule shouldn't reopen its pool to manual station selection
    # because the rule still exists and represents the user's intent.
    calendar_managed: set = set()
    try:
        from krevon.programming.pool_calendar_io import PoolCalendarIO
        for rule in PoolCalendarIO().list_rules():
            for p in rule.get("pools") or []:
                calendar_managed.add(p)
    except Exception as e:  # noqa: BLE001
        # If the pool-calendar table is missing (fresh install before
        # first PoolCalendarIO instantiation, etc.) just don't mark
        # anything — safer than blocking the whole pools listing.
        _log.debug("Pool-calendar lookup skipped: %s", e)
    for r in rows:
        r["is_calendar_managed"] = (not r["is_root"]) and (r["name"] in calendar_managed)

    # Sort: default first, then alphabetical by name (case-insensitive).
    rows.sort(key=lambda p: (0 if p["is_root"] else 1, p["name"].lower()))
    return {"pools": rows}


@router.get("/shows")
def list_shows(category: str = "shows"):
    """Distinct shows in the library, derived from `derived_tag` for the
    given category (defaults to 'shows' since that's where shows live).

    Returns one row per (tag, show_dir) pair with the episode count and
    a sample realpath. show_dir is computed by joining the configured
    library_root for the category to the tag — this is the same
    convention the scanner used to derive the tag from the path, so a
    Fix Show override saved with this show_dir will match all episodes
    correctly without any extra fuzzing.

    Used by the Fix Show modal's "pick a show" dropdown so the user
    doesn't have to type the container-side absolute path by hand.
    """
    import os as _os
    from krevon.station_manager import StationManager
    roots = StationManager().server_conf.get("library_roots") or {}
    root = (roots.get(category) or "").rstrip("/")
    if not root:
        return {"category": category, "shows": [], "library_root": None}

    io = LibraryIO()
    rows = io.list_entries(category=category)
    by_tag: dict = {}
    for r in rows:
        tag = r.get("derived_tag")
        if not tag:
            continue
        slot = by_tag.get(tag)
        if slot is None:
            by_tag[tag] = {
                "tag": tag,
                "show_dir": _os.path.join(root, tag),
                "episode_count": 1,
                "sample_realpath": r.get("realpath"),
            }
        else:
            slot["episode_count"] += 1
    shows = sorted(by_tag.values(), key=lambda s: s["tag"].lower())
    return {
        "category": category,
        "library_root": root,
        "shows": shows,
    }


@router.get("/tv-shows")
def list_tv_shows(offset: int = 0, limit: int = 25,
                  search: Optional[str] = None, health: bool = False,
                  sort: str = "alpha"):
    """Paginated list of distinct TV shows for the TV Shows browse
    page. Each entry has a poster_url (show-level if available, else
    season 1 fallback), episode_count, season_count, and tmdb_show_id.

    Query params:
      - offset: 0-based row offset (default 0)
      - limit: page size 1..200 (default 25)
      - search: optional case-insensitive substring of show_title or
                derived_tag
      - health: when true, also return per-show missing-data tallies
                (eps_missing_still / _enrichment / _chapters) for the
                "needs attention" filter. Heavier; the page only sets
                it in the fat-fetch filter mode.
    """
    sort = sort if sort in ("alpha", "added") else "alpha"
    return LibraryIO().list_shows(offset=offset, limit=limit,
                                  search=search, health=health,
                                  sort=sort)


@router.post("/tv-shows/{derived_tag}/health-ack",
             dependencies=[Depends(require_admin)])
async def ack_show_health(derived_tag: str, request: Request):
    """Acknowledge a show's current data gaps (needs-attention triage).
    Body: {"acks": {"enrichment": 2, "stills": 5, ...}} — snapshot
    counts the operator accepts; the show re-flags in a category only
    if its missing count grows past the acknowledged number. A count
    of 0 (or {"clear": true}) removes the acknowledgment."""
    require_master()
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    valid = {"enrichment", "stills", "chapters", "titles", "subs",
             "content"}
    from datetime import datetime as _dt
    from krevon.db_util import connect_db as _cdb
    conn = _cdb(LibraryIO().db_path)
    from krevon.library_io import ensure_health_acks
    ensure_health_acks(conn)
    if body.get("clear"):
        conn.execute("DELETE FROM health_acks WHERE derived_tag=?",
                     (derived_tag,))
    else:
        now = _dt.now().isoformat(timespec="seconds")
        for cat, cnt in (body.get("acks") or {}).items():
            if cat not in valid:
                continue
            try:
                cnt = int(cnt)
            except (TypeError, ValueError):
                continue
            if cnt <= 0:
                conn.execute(
                    "DELETE FROM health_acks WHERE derived_tag=? "
                    "AND category=?", (derived_tag, cat))
            else:
                conn.execute(
                    "INSERT INTO health_acks (derived_tag, category, "
                    "acked_count, acked_at) VALUES (?,?,?,?) "
                    "ON CONFLICT(derived_tag, category) DO UPDATE SET "
                    "acked_count=excluded.acked_count, "
                    "acked_at=excluded.acked_at",
                    (derived_tag, cat, cnt, now))
    conn.commit()
    rows = conn.execute(
        "SELECT category, acked_count FROM health_acks "
        "WHERE derived_tag=?", (derived_tag,)).fetchall()
    conn.close()
    return {"ok": True, "derived_tag": derived_tag,
            "acks": {r[0]: r[1] for r in rows}}


@router.post("/tv-shows/{derived_tag}/title-mode",
             dependencies=[Depends(require_admin)])
async def set_show_title_mode(derived_tag: str, request: Request):
    """Set or clear the episode-title mode lever. Body:
    {"mode": "auto" | "numbers" | "title" | "filename"} — 'auto'
    removes the row (default numbering behavior, audit re-eligible);
    'filename' locks the filenames as source of truth; 'title' keeps
    the title-match alignment auto-applied; 'numbers' dismisses the
    audit for good. Surfaced on the show detail page so the mode is
    a visible, reversible control instead of session archaeology."""
    require_master()
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    mode = str(body.get("mode") or "").strip().lower()
    if mode not in ("auto", "numbers", "title", "filename"):
        raise HTTPException(status_code=400,
                            detail="mode must be auto|numbers|title|filename")
    from krevon.episode_title_match import set_title_mode, _mode_conn
    if mode == "auto":
        with _mode_conn() as conn:
            conn.execute("DELETE FROM episode_match_modes "
                         "WHERE derived_tag=?", (derived_tag,))
            conn.commit()
    else:
        set_title_mode(derived_tag, mode)
    return {"ok": True, "derived_tag": derived_tag,
            "mode": None if mode == "auto" else mode}


@router.post("/tv-shows/{derived_tag}/break-mode",
             dependencies=[Depends(require_admin)])
async def set_show_break_mode(derived_tag: str, request: Request):
    """Commercials at the end for this show, on every station
    (2026-10-02): body {"commercials_at_end": true|false}. A flagged show
    plays straight through and its whole commercial pod airs at the end
    of its block. Takes effect on the next schedule regeneration."""
    require_master()
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    on = bool(body.get("commercials_at_end"))
    from krevon.show_break_mode import set_commercials_at_end
    user = getattr(getattr(request, "state", None), "user", None)
    set_commercials_at_end(derived_tag, on,
                           user=(user or {}).get("username")
                           if isinstance(user, dict) else None)
    return {"ok": True, "derived_tag": derived_tag,
            "commercials_at_end": on}


@router.post("/tv-shows/{derived_tag}/content-apply",
             dependencies=[Depends(require_admin)])
async def apply_show_content_matches(derived_tag: str, request: Request):
    """Adopt the content verifier's episode identification for flagged
    rows: each file takes the title/overview/air date/still of the
    TMDB episode its dialogue matched. Body: {"paths": [...]} — empty
    or absent means every current mismatch in the show. File numbering
    never changes. The rows re-verify immediately."""
    require_master()
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    from krevon import content_verify as cv
    paths = [str(p) for p in (body.get("paths") or []) if p]
    if not paths:
        paths = cv.current_mismatch_paths(derived_tag)
    written = cv.apply_best(paths)
    tally = cv.run_batch(show_tag=derived_tag)
    from krevon.episode_nfo import sync as _nfo_sync
    _nfo_sync(show_tag=derived_tag)
    return {"ok": True, "derived_tag": derived_tag, "applied": written,
            "reverified": dict(tally)}


@router.post("/tv-shows/{derived_tag}/content-confirm",
             dependencies=[Depends(require_admin)])
async def confirm_show_content(derived_tag: str, request: Request):
    """The operator checked flagged files and their labels are right:
    {"paths": [...]}. Their verdicts become 'confirmed' (until the title
    changes); nothing about the files changes."""
    require_master()
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    from krevon import content_verify as cv
    paths = [str(p) for p in (body.get("paths") or []) if p]
    if not paths:
        raise HTTPException(status_code=400, detail="paths required")
    from krevon.auth import current_user_from_request
    u = current_user_from_request(request)
    n = cv.confirm(paths, user=getattr(u, "username", None) or "operator",
                   show_tag=derived_tag)
    return {"ok": True, "derived_tag": derived_tag, "confirmed": n}


@router.get("/tv-shows/{derived_tag}/remove-preview",
            dependencies=[Depends(require_admin)])
def remove_show_preview(derived_tag: str):
    """What 'Remove show' would do: files, size, anything on the air,
    upcoming blocks, and the rules / station configs that name it."""
    require_master()
    from krevon import library_retire as lr
    out = lr.retire_show(derived_tag, record_by="preview", dry_run=True)
    if not out["files"]:
        raise HTTPException(status_code=404,
                            detail=f"No episodes of '{derived_tag}' in the library")
    return out


@router.post("/tv-shows/{derived_tag}/remove",
             dependencies=[Depends(require_admin)])
def remove_show(derived_tag: str, request: Request):
    """Every episode of the show to .Trash (each restorable from Library
    Admin until .Trash is emptied), out of sequences, schedules repaired,
    empty folders removed. A file on the air right now is skipped."""
    require_master()
    from krevon import library_retire as lr
    from krevon.auth import current_user_from_request
    u = current_user_from_request(request)
    who = getattr(u, "username", None) or "operator"
    out = lr.retire_show(derived_tag, record_by=who,
                         reason=f"show removed by {who}")
    if not out["files"]:
        raise HTTPException(status_code=404,
                            detail=f"No episodes of '{derived_tag}' in the library")
    return out


@router.get("/tv-shows/{derived_tag}/genre-class")
def get_show_genre_class(derived_tag: str):
    """The show's programming genres (the genre tags slots draw from):
    what it's filed under, whether that's automatic or the operator's
    pick, the automatic suggestion and why, and the choices."""
    from krevon.genre_classify import (BUCKET_LABELS, _conn, effective)
    conn = _conn()
    try:
        eff = effective(conn, derived_tag)
    finally:
        conn.close()
    return {"derived_tag": derived_tag, **eff,
            "choices": [{"key": k, "label": v}
                        for k, v in BUCKET_LABELS.items()]}


@router.post("/tv-shows/{derived_tag}/genre-class",
             dependencies=[Depends(require_admin)])
async def set_show_genre_class(derived_tag: str, request: Request):
    """Set the operator's programming genres: {"buckets": ["drama"]}.
    {"buckets": null} returns the show to automatic. The pick is also
    written to the show folder's tvshow.nfo (golden rule: survives a
    fresh import) and genre tag membership re-syncs immediately."""
    require_master()
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    buckets = body.get("buckets")
    if buckets is not None and not isinstance(buckets, list):
        raise HTTPException(status_code=400,
                            detail="buckets must be a list or null")
    from krevon.genre_classify import set_override
    return {"ok": True, "derived_tag": derived_tag,
            **set_override(derived_tag, buckets)}


@router.get("/tv-shows/{derived_tag}/rename-preview",
            dependencies=[Depends(require_admin)])
def rename_preview(derived_tag: str):
    """Title-less files in the show and whether each is DEFINITELY
    identified (content-verified) and ready to have its title written
    into the filename. Read-only."""
    require_master()
    from krevon.episode_rename import preview
    return preview(derived_tag)


@router.post("/tv-shows/{derived_tag}/rename-apply",
             dependencies=[Depends(require_admin)])
async def rename_apply(derived_tag: str, request: Request):
    """Rename the chosen files (body {"paths": [...]}) — each must still
    be 'ready' in a fresh preview. Sidecars and every per-file record
    move with the file; the episode number in the name never changes."""
    require_master()
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    paths = [str(p) for p in (body.get("paths") or []) if p]
    if not paths:
        raise HTTPException(status_code=400, detail="paths is required")
    from krevon.episode_rename import apply
    return {"ok": True, **apply(derived_tag, paths)}


@router.post("/tv-shows/{derived_tag}/unpin",
             dependencies=[Depends(require_admin)])
async def unpin_show_episode(derived_tag: str, request: Request):
    """Release an episode identity pin. Body: {"path": realpath}. The
    metadata stays as-is until the next refresh, which number-matches
    the file again."""
    require_master()
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    path = str(body.get("path") or "")
    if not path:
        raise HTTPException(status_code=400, detail="path is required")
    from krevon.episode_pins import unpin
    return {"ok": True, "derived_tag": derived_tag,
            "unpinned": unpin(path)}


@router.get("/tv-shows-stragglers")
def list_tv_show_stragglers():
    """Audit query for rows whose `tmdb_show_id` disagrees with the
    dominant identity of their `derived_tag`. Returns one entry per
    (derived_tag, straggler_tmdb_show_id) bucket so the operator
    can review + decide per-bucket (set a per-subfolder override,
    re-tag manually, or leave alone if intentional).

    Empty list = nothing to review (the common case post-cleanup).
    """
    return {"stragglers": LibraryIO().list_show_stragglers()}


@router.get("/tv-shows/{derived_tag}")
def get_tv_show(derived_tag: str):
    """Show detail: header fields + every episode grouped by season.
    Returns 404 if no library rows match the tag."""
    detail = LibraryIO().get_tv_show_detail(derived_tag)
    if detail is None:
        raise HTTPException(status_code=404, detail=f"No TV show with tag '{derived_tag}'")
    # Episodes TMDB lists that no file covers, by season — the page
    # shows them greyed among the real ones. Cached TMDB seasons only
    # (the nightly health pass keeps them filled), so this stays fast.
    try:
        from krevon import missing_episodes
        from krevon.content_verify import _conn as _cv_conn
        conn = _cv_conn()
        try:
            detail["missing"] = missing_episodes.by_season(
                missing_episodes.missing(conn, show_tag=derived_tag))
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001 — the page works without it
        _log.warning("missing episodes for %s: %s", derived_tag, e)
        detail["missing"] = {}
    return detail


@router.post("/tv-shows/{derived_tag}/tvmaze-stills", dependencies=[Depends(require_admin)])
def backfill_tvmaze_stills(derived_tag: str):
    """Fill episode stills from TVmaze for episodes that don't have
    one. TVmaze is free + keyless and covers a lot of classic/obscure
    US TV that TMDB lacks stills for (e.g. Cagney & Lacey S1).

    Operator-triggered per-show (button on the TV-show detail page).
    Only fills EMPTY episode_still_path — never overwrites a TMDB
    still or a custom uploaded one. Requires the episode's
    season_number + episode_number to be known (that's how we map to
    TVmaze); the rest stay for manual upload. Best-effort name match
    via TVmaze singlesearch; the response echoes the matched TVmaze
    show + id so the operator can sanity-check.
    """
    require_master()
    detail = LibraryIO().get_tv_show_detail(derived_tag)
    if detail is None:
        raise HTTPException(status_code=404,
                            detail=f"No TV show with tag '{derived_tag}'")
    import requests as _rq
    name = (detail.get("show_title") or derived_tag or "").strip()
    hdrs = {"User-Agent": "Krevon/1.0 (+library still backfill)"}
    try:
        r = _rq.get("https://api.tvmaze.com/singlesearch/shows",
                    params={"q": name}, headers=hdrs, timeout=8)
        if r.status_code == 404:
            return {"ok": False, "filled": 0,
                    "reason": f"TVmaze has no show matching {name!r}."}
        r.raise_for_status()
        show = r.json() or {}
        show_id = show.get("id")
        if not show_id:
            return {"ok": False, "filled": 0,
                    "reason": f"TVmaze returned no id for {name!r}."}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "filled": 0,
                "reason": f"TVmaze show lookup failed: {e}"}
    try:
        er = _rq.get(f"https://api.tvmaze.com/shows/{show_id}/episodes",
                     headers=hdrs, timeout=12)
        er.raise_for_status()
        tv_eps = er.json() or []
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "filled": 0,
                "reason": f"TVmaze episode list failed: {e}"}

    # Two maps so we can distinguish "TVmaze doesn't list this
    # episode" from "TVmaze lists it but has no image" — old shows
    # often have full episode lists with NO stills (e.g. Cagney &
    # Lacey: 125 eps, 0 images), same gap as TMDB.
    tv_se = set()
    tv_img = {}
    for e in tv_eps:
        s, n = e.get("season"), e.get("number")
        if s is None or n is None:
            continue
        key = (int(s), int(n))
        tv_se.add(key)
        img = e.get("image") or {}
        url = img.get("original") or img.get("medium")
        if url:
            tv_img[key] = url
    tvmaze_with_image = len(tv_img)

    io = LibraryIO()
    filled = 0
    skipped_existing = 0
    no_season_episode = 0      # our library row has no S·E to map on
    not_on_tvmaze = 0          # S·E not in TVmaze's episode list
    tvmaze_no_image = 0        # TVmaze has the episode but no still
    for season in detail.get("seasons", []):
        for ep in season.get("episodes", []):
            if (ep.get("episode_still_path") or "").strip():
                skipped_existing += 1
                continue
            sn, en = ep.get("season_number"), ep.get("episode_number")
            if sn is None or en is None:
                no_season_episode += 1
                continue
            key = (int(sn), int(en))
            if key not in tv_se:
                not_on_tvmaze += 1
                continue
            url = tv_img.get(key)
            if not url:
                tvmaze_no_image += 1
                continue
            try:
                io.update_entry_fields(ep["realpath"],
                                       {"episode_still_path": url})
                filled += 1
            except Exception as ex:  # noqa: BLE001
                _log.warning("tvmaze-stills: update failed for %s: %s",
                             ep.get("realpath"), ex)
    return {
        "ok": True,
        "show": name,
        "tvmaze_show": show.get("name"),
        "tvmaze_id": show_id,
        "tvmaze_episode_count": len(tv_eps),
        "tvmaze_with_image": tvmaze_with_image,
        "filled": filled,
        "skipped_existing": skipped_existing,
        "no_season_episode": no_season_episode,
        "not_on_tvmaze": not_on_tvmaze,
        "tvmaze_no_image": tvmaze_no_image,
    }


# --------------------------------------------------------------------
# Path-prefix TMDB overrides (per-subfolder show identity).
#
# Used for the "sequence chain folder" pattern: files physically
# inside a parent show's folder that should be tagged as a DIFFERENT
# TMDB show (e.g. Crusade episodes under Babylon_5/S06 because
# Crusade aired in B5's time slot and the operator wants them
# scheduled as one continuous run). See
# backlog/library_card_collision.md for the design.
#
# These endpoints live in /library/ rather than /catalogs/ because
# they target library_entries directly (the universal library), not
# the legacy per-station catalog_entries that show-overrides act on.
# --------------------------------------------------------------------

@router.get("/path-overrides")
def list_path_overrides():
    """Return every saved per-subfolder TMDB override."""
    from krevon.catalog_api import CatalogAPI as _CatalogAPI
    return {"overrides": _CatalogAPI.list_path_tmdb_overrides()}


@router.put("/path-overrides", dependencies=[Depends(require_admin)])
async def put_path_override(request: Request):
    """Create or update a per-subfolder TMDB override.

    Body: {"path_prefix": str, "tmdb_show_id": int}

    The path_prefix is matched against each file's full realpath at
    enrichment time, longest-prefix wins. The show title is fetched
    from TMDB (when an API key is configured) and stored alongside
    so the UI can display a human-readable label without an extra
    roundtrip.
    """
    require_master()
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body.")
    if not isinstance(body, dict):
        body = {}

    path_prefix = (body.get("path_prefix") or "").strip()
    if not path_prefix:
        raise HTTPException(status_code=400, detail="path_prefix is required.")
    try:
        tmdb_show_id = int(body.get("tmdb_show_id"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="tmdb_show_id must be an integer.")

    # Fetch the show title from TMDB for the friendly display label,
    # same pattern as the show-override endpoint.
    show_title = None
    try:
        from krevon.station_manager import StationManager as _SM
        server_conf = _SM().server_conf or {}
        api_key = server_conf.get("tmdb_api_key")
    except Exception:
        api_key = None
    if api_key:
        try:
            import requests as _req
            import asyncio as _asyncio
            resp = await _asyncio.to_thread(
                _req.get,
                f"https://api.themoviedb.org/3/tv/{tmdb_show_id}",
                params={"api_key": api_key, "language": "en-US"},
                timeout=6,
            )
            if resp.ok:
                show_title = (resp.json() or {}).get("name")
        except Exception:
            pass

    from krevon.catalog_api import CatalogAPI as _CatalogAPI
    _CatalogAPI.put_path_tmdb_override(path_prefix, tmdb_show_id, show_title)
    return {
        "ok": True,
        "path_prefix": path_prefix,
        "tmdb_show_id": tmdb_show_id,
        "show_title": show_title,
    }


@router.delete("/path-overrides/{path_prefix_encoded:path}", dependencies=[Depends(require_admin)])
def delete_path_override(path_prefix_encoded: str):
    """Remove the path override for the given prefix. Must be URL-
    encoded (slashes become %2F)."""
    require_master()
    import urllib.parse
    path_prefix = urllib.parse.unquote(path_prefix_encoded)
    from krevon.catalog_api import CatalogAPI as _CatalogAPI
    n = _CatalogAPI.delete_path_tmdb_override(path_prefix)
    return {"deleted": path_prefix, "rows_removed": n}


@router.post("/path-overrides/apply", dependencies=[Depends(require_admin)])
async def apply_path_override(request: Request):
    """Re-enrich every library_entries row matching a saved path
    override. Clears the TMDB-sourced columns on those rows so the
    next enrichment pass picks them up clean, then kicks the
    fire-and-forget enrich worker.

    Body: {"path_prefix": str}
    """
    require_master()
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body.")
    path_prefix = (body.get("path_prefix") or "").strip()
    if not path_prefix:
        raise HTTPException(status_code=400, detail="path_prefix is required.")

    from krevon.catalog_api import CatalogAPI as _CatalogAPI
    overrides = {o["path_prefix"]: o for o in _CatalogAPI.list_path_tmdb_overrides()}
    if path_prefix not in overrides:
        raise HTTPException(
            status_code=404,
            detail=f"No path override found for '{path_prefix}'. Save one first.",
        )

    # Clear TMDB columns on every library_entries row whose realpath
    # is under the prefix, so the enricher will re-process them.
    from krevon.db_util import connect_db as _connect_db
    io = LibraryIO()
    rp_prefix = path_prefix.replace("\\", "/").rstrip("/") + "/"
    cleared = 0
    with _connect_db(io.db_path) as conn:
        cur = conn.cursor()
        cur.execute(
            """UPDATE library_entries
               SET show_title = NULL,
                   season_number = NULL,
                   episode_number = NULL,
                   episode_title = NULL,
                   episode_overview = NULL,
                   episode_air_date = NULL,
                   episode_still_path = NULL,
                   tmdb_show_id = NULL,
                   metadata_source = NULL,
                   metadata_fetched_at = NULL,
                   updated_at = CURRENT_TIMESTAMP
               WHERE category = 'shows'
                 AND (realpath = ? OR realpath LIKE ?)""",
            (path_prefix.rstrip("/"), rp_prefix + "%"),
        )
        cleared = cur.rowcount
        cur.close()
        conn.commit()

    # Kick the enrichment worker. Re-uses the existing fire-and-
    # forget path so the same /library/enrich/status polling works.
    import threading as _threading
    from krevon import enrich_progress as _enrich_progress
    progress = _enrich_progress.get()
    snap = progress.snapshot()
    already_running = snap.get("state") == "running"
    if not already_running:
        from krevon.library_enrich import enrich_library as _do
        def _bg():
            try:
                _do(category="shows", trigger="manual")
            except Exception as e:  # noqa: BLE001
                _log.exception("apply_path_override enrich failed: %s", e)
                try:
                    progress.finish_run(error=repr(e))
                except Exception:
                    pass
        t = _threading.Thread(target=_bg, name="krevon-enrich-path-apply", daemon=True)
        t.start()

    return {
        "ok": True,
        "path_prefix": path_prefix,
        "tmdb_show_id": overrides[path_prefix]["tmdb_show_id"],
        "cleared_rows": cleared,
        "enrichment_started": not already_running,
        "status_url": "/library/enrich/status",
    }


# --------------------------------------------------------------------
# Music library browse — mirrors TV Shows but for category='music'.
# Artist = show, Album = season, Track = episode.
# --------------------------------------------------------------------

@router.get("/music/artists")
def list_music_artists(offset: int = 0, limit: int = 25, search: Optional[str] = None):
    """Paginated list of distinct artists in the music library. Each
    entry has a representative album-art `poster_url`, `album_count`,
    and `track_count`. Query params mirror /library/tv-shows: offset,
    limit (1-500, default 25), optional substring search on artist
    or derived_tag."""
    return LibraryIO().list_artists(offset=offset, limit=limit, search=search)


@router.get("/music/albums")
def list_music_albums(offset: int = 0, limit: int = 25, search: Optional[str] = None):
    """Paginated list of distinct (artist, album) pairs — powers the
    standalone Albums browse grid on the music channel. Mirrors
    /library/music/artists query params."""
    return LibraryIO().list_albums(offset=offset, limit=limit, search=search)


@router.get("/music/search")
def search_music(q: str = "", limit: int = 30):
    """Combined music search (artists + albums + tracks) for the
    channel's Search screen. Reads the local synced DB like the other
    /music browse endpoints, so it works on a player box too — no
    master proxy needed."""
    return LibraryIO().search_music(q, limit=limit)


# NOTE (review 2026-10-03): the playlist and recently-played routes below
# stay open on purpose — the on-TV music app drives them from a player's
# webview with no session, like /player/*. The EDIT routes further down
# (artist / album / track fields, refetch) and the directory picker are
# portal-only and admin-gated.

# ---- Music playlists (master-global; P2). Playlists live ONLY in
# the master DB (one source of truth, every TV shares them). On a
# PLAYER box the shared library router would otherwise hit the
# player's read-only synced mirror — so the player transparently
# proxies every playlist call to master (checked BEFORE
# require_master so the player isn't blocked). Same-origin to the
# player → no CORS; mirrors how PPV reaches master. ----

def _pl_master(method: str, subpath: str, body=None):
    """Forward a playlist call to the master and return its JSON.
    Player-only path. Raises HTTPException mirroring master's status
    so the page sees the same errors it would on the master."""
    from krevon.station_manager import StationManager
    import requests as _rq
    base = (StationManager().server_conf.get("master_url") or "").rstrip("/")
    if not base:
        raise HTTPException(status_code=503,
                            detail="master_url not configured on this player")
    url = f"{base}/library/music/playlists{subpath}"
    try:
        r = _rq.request(method, url, json=body, timeout=10)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502,
                            detail=f"master unreachable: {e}")
    if r.status_code >= 400:
        detail = r.text
        try:
            detail = r.json().get("detail", detail)
        except Exception:  # noqa: BLE001
            pass
        raise HTTPException(status_code=r.status_code, detail=detail)
    return r.json() if r.content else {"ok": True}


# ---- Recently played (master-global, same player→master proxy
# pattern as playlists). Players record/read recents on the master
# so every TV shares one list. ----

def _recent_master(method: str, body=None, params=None):
    from krevon.station_manager import StationManager
    import requests as _rq
    base = (StationManager().server_conf.get("master_url") or "").rstrip("/")
    if not base:
        raise HTTPException(status_code=503,
                            detail="master_url not configured on this player")
    url = f"{base}/library/music/recent"
    try:
        r = _rq.request(method, url, json=body, params=params, timeout=10)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502,
                            detail=f"master unreachable: {e}")
    if r.status_code >= 400:
        raise HTTPException(status_code=r.status_code, detail=r.text)
    return r.json() if r.content else {"ok": True}


@router.get("/music/recent")
def list_music_recent(limit: int = 24):
    if is_player():
        return _recent_master("GET", params={"limit": limit})
    return {"recent": LibraryIO().list_recent(limit=limit)}


@router.post("/music/recent")
async def add_music_recent(request: Request):
    body = await request.json()
    if is_player():
        return _recent_master("POST", body)
    require_master()
    b = body if isinstance(body, dict) else {}
    LibraryIO().record_recent(
        b.get("kind"), b.get("ref"), b.get("title"), b.get("art"))
    return {"ok": True}


@router.get("/music/playlists")
def list_music_playlists():
    if is_player():
        return _pl_master("GET", "")
    return {"playlists": LibraryIO().list_playlists()}


@router.post("/music/playlists")
async def create_music_playlist(request: Request):
    body = await request.json()
    if is_player():
        return _pl_master("POST", "", body)
    require_master()
    name = (body or {}).get("name") if isinstance(body, dict) else None
    return {"ok": True, "playlist": LibraryIO().create_playlist(name or "")}


@router.get("/music/playlists/{pid}")
def get_music_playlist(pid: int):
    if is_player():
        return _pl_master("GET", f"/{pid}")
    d = LibraryIO().get_playlist(pid)
    if d is None:
        raise HTTPException(status_code=404, detail=f"No playlist {pid}")
    return d


@router.put("/music/playlists/{pid}")
async def rename_music_playlist(pid: int, request: Request):
    body = await request.json()
    if is_player():
        return _pl_master("PUT", f"/{pid}", body)
    require_master()
    name = (body or {}).get("name") if isinstance(body, dict) else None
    if not LibraryIO().rename_playlist(pid, name or ""):
        raise HTTPException(status_code=400,
                            detail="playlist not found or empty name")
    return {"ok": True}


@router.delete("/music/playlists/{pid}")
def delete_music_playlist(pid: int):
    if is_player():
        return _pl_master("DELETE", f"/{pid}")
    require_master()
    if not LibraryIO().delete_playlist(pid):
        raise HTTPException(status_code=404, detail=f"No playlist {pid}")
    return {"ok": True}


@router.post("/music/playlists/{pid}/tracks")
async def add_music_playlist_tracks(pid: int, request: Request):
    """Append library_entries ids. One id = per-song add; many =
    per-album add (order preserved). Already-present ids are skipped
    so re-adding an album doesn't duplicate."""
    body = await request.json()
    if is_player():
        return _pl_master("POST", f"/{pid}/tracks", body)
    require_master()
    ids = (body or {}).get("entry_ids") if isinstance(body, dict) else None
    if not isinstance(ids, list) or not ids:
        raise HTTPException(status_code=400, detail="entry_ids[] required")
    added = LibraryIO().add_tracks_to_playlist(pid, ids)
    return {"ok": True, "added": added}


@router.delete("/music/playlists/{pid}/tracks/{position}")
def remove_music_playlist_track(pid: int, position: int):
    if is_player():
        return _pl_master("DELETE", f"/{pid}/tracks/{position}")
    require_master()
    if not LibraryIO().remove_playlist_track(pid, position):
        raise HTTPException(status_code=404,
                            detail="playlist or position not found")
    return {"ok": True}


@router.get("/music/artists/{artist_name}")
def get_music_artist(artist_name: str):
    """Artist detail — albums with their tracks. Returns 404 when no
    library rows match the artist name."""
    detail = LibraryIO().get_artist_detail(artist_name)
    if detail is None:
        raise HTTPException(status_code=404, detail=f"No music artist named '{artist_name}'")
    return detail


@router.put("/music/artists/{artist_name}", dependencies=[Depends(require_admin)])
async def update_music_artist(artist_name: str, request: Request):
    """Admin-edit artist fields. Body: {artist, description,
    poster_override_url, musicbrainz_artist_id}. Only provided fields
    are updated; omitted fields stay put. When musicbrainz_artist_id
    changes, the enricher is triggered inline so the new pin takes
    effect immediately (album art etc.)."""
    from krevon.server.api.role_guard import require_master
    require_master()
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Body must be JSON object.")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Body must be JSON object.")

    io = LibraryIO()
    current = io.get_artist_detail(artist_name)
    if current is None:
        raise HTTPException(status_code=404, detail=f"No music artist named '{artist_name}'")

    import re as _re
    _MBID_RE = _re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", _re.IGNORECASE)

    updates: Dict[str, Any] = {}
    for k in ("artist", "description", "poster_override_url", "musicbrainz_artist_id"):
        if k in body:
            v = body[k]
            if isinstance(v, str):
                v = v.strip() or None
            if k == "musicbrainz_artist_id" and v is not None:
                if not _MBID_RE.match(v):
                    raise HTTPException(
                        status_code=400,
                        detail=f"Invalid MusicBrainz ID format: '{v}'. Expected a 36-char UUID like 6d072aa8-c851-49c5-92f9-cbca05f4bed9 (copy it from the URL on musicbrainz.org).",
                    )
            updates[k] = v

    rows = io.update_artist_fields(artist_name, updates)

    # If the MBID was pinned or changed, run enrichment synchronously
    # so the art/description refresh before the page reloads.
    result: Dict[str, Any] = {"ok": True, "rows_updated": rows, "updates": updates}
    if "musicbrainz_artist_id" in updates:
        try:
            from krevon.music_enricher import enrich_artist
            # Re-fetch using the NEW name if the artist was also renamed.
            name_for_enrich = updates.get("artist") or artist_name
            result["enrich_summary"] = enrich_artist(name_for_enrich, force=True)
        except Exception as e:
            result["enrich_error"] = str(e)
    return result


@router.put("/music/albums/{artist_name}/{album_name}", dependencies=[Depends(require_admin)])
async def update_music_album(artist_name: str, album_name: str, request: Request):
    """Per-album edits. Body: {album_override, musicbrainz_release_id}.
    Every track row of (artist, album) is updated in one shot so the
    rename / pin is shared across the whole album.

    `album_name` in the URL is the RAW album column value (the one
    that groups the tracks in get_artist_detail). Pass the effective
    name the UI displays only if no override is in play yet — once
    renamed, the URL must use the original raw name to hit the rows.
    The UI tracks this via the album_raw field from get_artist_detail.

    If the PUT body's musicbrainz_release_id differs from the stored
    value (and is non-empty), re-enriches the artist so this album's
    art comes from the new release immediately. Empty-string → clear
    pin, no refetch (next global refetch will re-search). MBID format
    is validated with the same regex as the artist pin.
    """
    require_master()
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Body must be JSON object.")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Body must be JSON object.")

    import re as _re
    _MBID_RE = _re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", _re.IGNORECASE)

    io = LibraryIO()
    # Fetch current album state so we can detect MBID changes for
    # the refetch trigger (mirrors the tmdb_show_id refetch path).
    detail = io.get_artist_detail(artist_name)
    if detail is None:
        raise HTTPException(status_code=404, detail=f"No music artist named '{artist_name}'")
    current_album = next(
        (a for a in (detail.get("albums") or [])
         if (a.get("album_raw") or a.get("album")) == album_name),
        None,
    )
    if current_album is None:
        raise HTTPException(status_code=404,
                            detail=f"No album '{album_name}' for artist '{artist_name}'")
    current_release = current_album.get("musicbrainz_release_id")

    updates: dict = {}
    for k in ("album_override", "musicbrainz_release_id"):
        if k in body:
            v = body[k]
            if isinstance(v, str):
                v = v.strip() or None
            if k == "musicbrainz_release_id" and v is not None:
                if not _MBID_RE.match(v):
                    raise HTTPException(
                        status_code=400,
                        detail=f"Invalid MusicBrainz release ID '{v}'. Expected a 36-char UUID (copy from musicbrainz.org/release/…).",
                    )
            updates[k] = v
    if not updates:
        raise HTTPException(status_code=400, detail="No allowed fields in body.")

    rows = io.update_album_fields(artist_name, album_name, updates)
    result: dict = {
        "ok": True,
        "rows_updated": rows,
        "artist": artist_name,
        "album": album_name,
    }

    new_release = updates.get("musicbrainz_release_id", current_release)
    if ("musicbrainz_release_id" in updates
            and new_release
            and new_release != current_release):
        try:
            from krevon.music_enricher import enrich_artist
            result["enrich_summary"] = enrich_artist(artist_name, force=True)
        except Exception as e:
            result["enrich_error"] = str(e)
    return result


@router.put("/music/tracks/{entry_id}", dependencies=[Depends(require_admin)])
async def update_music_track(entry_id: int, request: Request):
    """Per-track edit — currently just track_title_override. Pass
    null/empty string to clear an override (track reverts to the ID3
    tag / path-derived title)."""
    require_master()
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Body must be JSON object.")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Body must be JSON object.")

    updates: dict = {}
    for field in ("track_title_override", "artist_override"):
        if field in body:
            v = body[field]
            if isinstance(v, str):
                v = v.strip() or None
            updates[field] = v
    if not updates:
        raise HTTPException(status_code=400, detail="No allowed fields in body.")

    rows = LibraryIO().update_track_fields(entry_id, updates)
    if rows == 0:
        raise HTTPException(status_code=404,
                            detail=f"No music track with id={entry_id}")
    return {"ok": True, "rows_updated": rows, "id": entry_id}


@router.post("/music/artists/{artist_name}/refetch", dependencies=[Depends(require_admin)])
def refetch_music_artist(artist_name: str, force: bool = False):
    """Run a MusicBrainz + Cover Art Archive pass for this artist.
    Fills missing album art on every library row for albums that
    match a MusicBrainz release. Returns a summary dict — see
    krevon.music_enricher.enrich_artist for the shape.

    `force=true` refetches art even when tracks already have an
    image_url (useful to replace a low-quality sibling cover.jpg
    with the Cover Art Archive version)."""
    from krevon.server.api.role_guard import require_master
    require_master()
    try:
        from krevon.music_enricher import enrich_artist
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"music_enricher import failed: {e}")
    try:
        summary = enrich_artist(artist_name, force=force)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"enrich failed: {e}")
    return summary


@router.get("/movies")
def list_movies(offset: int = 0, limit: int = 25,
                search: Optional[str] = None,
                ppv_only: bool = False,
                genre: Optional[str] = None,
                sort: str = "alpha"):
    """Paginated list of library movies for the Movies browse page.
    Each entry carries the ppv_available flag so the grid can render
    the per-movie checkbox without a second roundtrip.

    Query params:
      - offset: 0-based row offset (default 0)
      - limit: page size 1..500 (default 25)
      - search: optional substring match on title
      - ppv_only: restrict to rentable movies (used by admin PPV page)
      - genre: optional exact-match on a TMDB genre name (server-side
        so pagination stays honest across the whole library)
      - sort: "alpha" (default, A–Z by title) or "added" (newest
        added to the library first, by created_at)
    """
    sort = sort if sort in ("alpha", "added") else "alpha"
    return LibraryIO().list_movies(
        offset=offset, limit=limit, search=search, ppv_only=ppv_only,
        genre=genre, sort=sort,
    )


@router.get("/movies/genres")
def list_movie_genres():
    """Distinct genre names present across all movies — feeds the
    Movies-page Genre dropdown. Only genres actually in the library
    appear (mirrors the PPV page's honest list)."""
    return {"genres": LibraryIO().distinct_movie_genres()}


@router.post("/entries/refetch-igdb", dependencies=[Depends(require_admin)])
async def refetch_igdb(request: Request):
    """Re-fetch a single game's metadata from IGDB.

    Body: {realpath: str, query?: str, system?: str, igdb_game_id?: int}.

    Resolution order:
      1. igdb_game_id passed → fetch that exact game
      2. query passed → use as IGDB search string
      3. derive query from the row's filename via
         igdb_client.clean_filename_for_search

    `system` (lowercase platform slug like 'nes' / 'snes') filters
    multi-match results to that platform. Without it, you can get
    e.g. PS1 versions of a NES game in the picker.

    Response:
      - {preview: {title, release_year, description, image_url,
                   igdb_game_id}} for single-match auto-apply
      - {results: [...]} for multi-match user-picker UI
      - {results: []} for no-match
    """
    require_master()
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Body must be JSON object.")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Body must be JSON object.")

    realpath = body.get("realpath")
    if not realpath or not isinstance(realpath, str):
        raise HTTPException(status_code=400, detail="`realpath` required.")
    row = _require_existing_row(realpath)

    # Use the row's recorded system if the body didn't specify one.
    system = body.get("system") or row.get("system")
    igdb_id = body.get("igdb_game_id")
    if igdb_id is not None and not isinstance(igdb_id, int):
        try:
            igdb_id = int(igdb_id)
        except (ValueError, TypeError):
            igdb_id = None
    query_override = body.get("query")
    # Filename = the basename of the realpath (cleaner uses the
    # extension to decide where to truncate).
    import os as _os
    filename = _os.path.basename(realpath)

    from krevon import igdb_client
    try:
        return igdb_client.fetch_for_filename(
            filename=filename,
            system_slug=system,
            igdb_game_id=igdb_id,
            query_override=query_override,
        )
    except igdb_client.IgdbAuthError as e:
        raise HTTPException(status_code=503, detail=f"IGDB auth: {e}")
    except igdb_client.IgdbApiError as e:
        raise HTTPException(status_code=502, detail=f"IGDB API: {e}")


# --------------------------------------------------------------------
# Bulk enrich — background-task architecture (2026-04-25)
# --------------------------------------------------------------------
#
# Earlier design: synchronous request handler that processed up to 50
# games per call, frontend looped batches. Two real problems:
#   1. Each batch blocked FastAPI's event loop for ~12s of synchronous
#      requests calls → admin portal became unresponsive during runs.
#   2. Loop driven by browser → tab close = job dies; status visibility
#      was a small toolbar text update; "did it finish" was unclear.
#
# New design:
#   POST /library/games/enrich-system/start?system=<slug>  → {job_id}
#       Spawns a daemon thread that pulls the FULL unenriched list ONCE
#       at start, walks it sequentially, updates the in-memory job
#       record as it goes. Returns immediately. Refuses if a job for
#       the same system is already running (409).
#
#   GET  /library/games/enrich-system/status?job_id=<id>   → {job}
#       Snapshot of the in-memory job state. Frontend polls every ~1s
#       to render progress bar + final report.
#
#   POST /library/games/enrich-system/cancel?job_id=<id>   → {ok: true}
#       Sets the job's cancel flag — worker checks before each game and
#       exits cleanly.
#
# Job state is in-memory only (process restart loses it). Acceptable
# because completion is fast (~3-5min for 858 games) and the only
# downside of a restart is the admin clicks "enrich" again. If we ever
# need durability across restarts, persist the state dict to a small
# JSON file on each update.

import threading
import uuid
from typing import Dict as _Dict

_enrich_jobs: _Dict[str, dict] = {}
_enrich_lock = threading.Lock()


def _enrich_worker(job_id: str):
    """Run the full enrichment for one system, end to end. Updates the
    in-memory job record after every game. Honors cancellation. Never
    re-tries a failed/skipped game in the same run (avoids a wedge
    seen in testing where the loop hammered the same multi-match
    rows forever)."""
    from krevon import igdb_client
    import os as _os
    from datetime import datetime as _dt

    with _enrich_lock:
        job = _enrich_jobs.get(job_id)
        if not job:
            return
        sys = job["system"]

    try:
        io = LibraryIO()
        # Pull full candidate list ONCE at start. Don't re-query mid-run
        # — re-querying caused the previous design to loop forever on
        # IGDB-no-match games (they stayed in the candidate set).
        candidates = io.list_unenriched_games(system=sys, limit=10000)
        with _enrich_lock:
            job["total"] = len(candidates)
            job["status"] = "running"

        for game in candidates:
            with _enrich_lock:
                if job.get("cancel_requested"):
                    job["status"] = "cancelled"
                    job["completed_at"] = _dt.now().isoformat(timespec="seconds")
                    return

            realpath = game.get("realpath")
            if not realpath:
                with _enrich_lock:
                    job["skipped"] += 1
                    job["processed"] += 1
                continue

            try:
                result = igdb_client.fetch_for_filename(
                    filename=_os.path.basename(realpath),
                    system_slug=sys,
                    auto_pick_top=True,
                )
            except igdb_client.IgdbAuthError as e:
                with _enrich_lock:
                    job["status"] = "auth-error"
                    job["error"] = str(e)
                    job["completed_at"] = _dt.now().isoformat(timespec="seconds")
                return
            except igdb_client.IgdbApiError as e:
                with _enrich_lock:
                    job["failed"] += 1
                    job["processed"] += 1
                    if len(job["sample_failures"]) < 10:
                        job["sample_failures"].append({
                            "title": game.get("title", ""),
                            "error": str(e)[:200],
                        })
                igdb_client.bulk_enrich_pause()
                continue

            preview = result.get("preview")
            if not preview:
                with _enrich_lock:
                    job["unmatched"] += 1
                    job["processed"] += 1
                    if len(job["sample_unmatched"]) < 10:
                        job["sample_unmatched"].append(game.get("title", ""))
                igdb_client.bulk_enrich_pause()
                continue

            fields = {
                "metadata_source": "igdb",
                "metadata_fetched_at": _dt.now().isoformat(timespec="seconds"),
            }
            if preview.get("title"):        fields["title"]         = preview["title"]
            if preview.get("description"):  fields["description"]   = preview["description"]
            if preview.get("release_year"): fields["release_year"]  = preview["release_year"]
            if preview.get("image_url"):    fields["image_url"]     = preview["image_url"]
            if preview.get("igdb_game_id"): fields["igdb_game_id"]  = preview["igdb_game_id"]
            try:
                io.update_entry_fields(realpath, fields)
                with _enrich_lock:
                    job["succeeded"] += 1
                    job["processed"] += 1
            except Exception as e:  # noqa: BLE001
                with _enrich_lock:
                    job["failed"] += 1
                    job["processed"] += 1
                    if len(job["sample_failures"]) < 10:
                        job["sample_failures"].append({
                            "title": game.get("title", ""),
                            "error": f"DB write failed: {e}",
                        })
            igdb_client.bulk_enrich_pause()

        with _enrich_lock:
            job["status"] = "complete"
            job["completed_at"] = _dt.now().isoformat(timespec="seconds")
    except Exception as e:  # noqa: BLE001
        with _enrich_lock:
            j = _enrich_jobs.get(job_id)
            if j:
                j["status"] = "error"
                j["error"] = str(e)
                j["completed_at"] = _dt.now().isoformat(timespec="seconds")


@router.post("/games/enrich-system/start", dependencies=[Depends(require_admin)])
def enrich_system_start(system: str):
    """Start a background enrichment job for a whole system. Returns
    immediately with a job_id. Frontend polls /status?job_id=... for
    progress. Refuses with 409 if a job for the same system is already
    running."""
    require_master()
    sys = (system or "").lower().strip()
    if not sys:
        raise HTTPException(status_code=400, detail="`system` query param required.")

    from datetime import datetime as _dt
    with _enrich_lock:
        # Reject if a job for this system is already running.
        for j in _enrich_jobs.values():
            if j["system"] == sys and j["status"] in ("starting", "running"):
                raise HTTPException(
                    status_code=409,
                    detail=f"enrichment already running for {sys} (job {j['id']})",
                )
        # Garbage-collect old completed jobs so the dict doesn't grow
        # unbounded. Keep last 20 across all systems.
        completed = [(jid, j) for jid, j in _enrich_jobs.items()
                     if j["status"] not in ("starting", "running")]
        completed.sort(key=lambda kv: kv[1].get("started_at", ""))
        for jid, _ in completed[:-20]:
            del _enrich_jobs[jid]

        job_id = str(uuid.uuid4())
        job = {
            "id": job_id,
            "system": sys,
            "status": "starting",
            "started_at": _dt.now().isoformat(timespec="seconds"),
            "completed_at": None,
            "total": 0,             # filled in by worker after candidate-fetch
            "processed": 0,
            "succeeded": 0,         # auto-applied a top match
            "unmatched": 0,         # IGDB returned 0 results
            "skipped": 0,           # row had no realpath / structural skip
            "failed": 0,            # IGDB API or DB error
            "sample_unmatched": [],  # first 10 titles
            "sample_failures": [],   # first 10 {title, error}
            "cancel_requested": False,
            "error": None,
        }
        _enrich_jobs[job_id] = job

    threading.Thread(target=_enrich_worker, args=(job_id,), daemon=True).start()
    return {"job_id": job_id}


@router.get("/games/enrich-system/status")
def enrich_system_status(job_id: str):
    """Snapshot of an in-flight or recently-completed enrichment job."""
    with _enrich_lock:
        job = _enrich_jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail=f"no such job: {job_id}")
        return dict(job)


@router.post("/games/enrich-system/cancel", dependencies=[Depends(require_admin)])
def enrich_system_cancel(job_id: str):
    """Request a running job to stop after the current game completes.
    No-op if the job already finished."""
    require_master()
    with _enrich_lock:
        job = _enrich_jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail=f"no such job: {job_id}")
        if job["status"] in ("starting", "running"):
            job["cancel_requested"] = True
            return {"ok": True, "status": job["status"]}
    return {"ok": True, "status": job.get("status")}


# Legacy synchronous endpoint — kept for rollback. New UI uses
# /start + /status. Will remove after the polished UI ships and proves
# stable on the test rig.
@router.post("/games/enrich-system", dependencies=[Depends(require_admin)])
async def enrich_system(system: str, limit: int = 50):
    """Bulk-enrich every un-enriched game for a given system. Useful
    after a fresh scan to populate covers + descriptions for an
    entire platform without clicking through 800 games one by one.

    Query params:
      - system: lowercase platform slug ('nes', 'snes', …) (required)
      - limit: max games to enrich in this call (default 50, hard
        max 200). Bulk runs are paced at ~4/sec to stay under
        IGDB's free-tier rate limit; 50 = ~12s, 200 = ~50s.

    For each unenriched game, derives a search query from the
    filename, takes the top match (no user picker — bulk is best-
    effort), writes title/description/release_year/image_url/
    igdb_game_id back to the row + stamps metadata_source='igdb'.

    Returns: {system, attempted, succeeded, skipped, failed,
              elapsed_s, sample_failures: [...]}.
    """
    require_master()
    sys = (system or "").lower().strip()
    if not sys:
        raise HTTPException(status_code=400, detail="`system` query param required.")
    limit = max(1, min(200, int(limit)))

    # Pull "needs-enrichment" games via direct SQL — NOT through the
    # paginated list_games. Earlier bug: list_games(offset=0) always
    # returned the same first 50 alphabetical games. Once those got
    # enriched (or were locked into multi-match purgatory), the loop
    # either terminated immediately OR hammered IGDB with the same
    # skipped rows forever. list_unenriched_games returns the FIRST N
    # candidates by id; after each batch fully processes them, those
    # rows drop out of the candidate set and the next batch returns
    # the next chunk naturally.
    io = LibraryIO()
    candidates = io.list_unenriched_games(system=sys, limit=limit)
    attempted = len(candidates)
    remaining_after = io.count_unenriched_games(sys)

    if attempted == 0:
        return {
            "system": sys,
            "attempted": 0, "succeeded": 0, "skipped": 0, "failed": 0,
            "elapsed_s": 0.0, "sample_failures": [],
            "note": "No unenriched games — every visible row already has metadata.",
        }

    from krevon import igdb_client
    import os as _os
    import asyncio
    from datetime import datetime as _dt

    started = _dt.now()

    def _drain_batch():
        """Synchronous body of the bulk-enrich loop. Wrapped in
        asyncio.to_thread below so the event loop stays free to serve
        portal requests while IGDB calls happen on a worker thread.
        Same rationale as /library/enrich (added 2026-05-02 prod
        cutover). The throttle (`igdb_client.bulk_enrich_pause`) is
        what keeps us under IGDB's free-tier rate limit; releasing
        the event loop just stops the master from looking dead to
        every other request during a bulk run."""
        s_succeeded = 0
        s_skipped = 0
        s_failed = 0
        s_sample_failures: List[Dict[str, str]] = []
        for game in candidates:
            realpath = game.get("realpath")
            if not realpath:
                s_skipped += 1
                continue
            try:
                result = igdb_client.fetch_for_filename(
                    filename=_os.path.basename(realpath),
                    system_slug=sys,
                    # Bulk mode: take top search result rather than
                    # skipping multi-match. IGDB ranks by relevance
                    # and the top is almost always the canonical game
                    # for retro titles. Trades occasional wrong-pick
                    # for ~10x higher bulk-enrich success rate.
                    # Per-game manual refetch (interactive) keeps the
                    # picker UX.
                    auto_pick_top=True,
                )
            except igdb_client.IgdbAuthError:
                # Auth errors are fatal — re-raise; outer handler
                # converts to HTTPException 503.
                raise
            except igdb_client.IgdbApiError as e:
                s_failed += 1
                if len(s_sample_failures) < 5:
                    s_sample_failures.append({
                        "title": game.get("title", ""),
                        "error": str(e)[:200],
                    })
                igdb_client.bulk_enrich_pause()
                continue

            preview = result.get("preview")
            if not preview:
                # Multi-match or no-match. Bulk doesn't pick; skip.
                s_skipped += 1
                igdb_client.bulk_enrich_pause()
                continue

            fields = {
                "metadata_source": "igdb",
                "metadata_fetched_at": _dt.now().isoformat(timespec="seconds"),
            }
            if preview.get("title"):        fields["title"]         = preview["title"]
            if preview.get("description"):  fields["description"]   = preview["description"]
            if preview.get("release_year"): fields["release_year"]  = preview["release_year"]
            if preview.get("image_url"):    fields["image_url"]     = preview["image_url"]
            if preview.get("igdb_game_id"): fields["igdb_game_id"]  = preview["igdb_game_id"]
            try:
                io.update_entry_fields(realpath, fields)
                s_succeeded += 1
            except Exception as e:  # noqa: BLE001
                s_failed += 1
                if len(s_sample_failures) < 5:
                    s_sample_failures.append({
                        "title": game.get("title", ""),
                        "error": f"DB write failed: {e}",
                    })
            igdb_client.bulk_enrich_pause()

        return s_succeeded, s_skipped, s_failed, s_sample_failures

    try:
        succeeded, skipped, failed, sample_failures = await asyncio.to_thread(_drain_batch)
    except igdb_client.IgdbAuthError as e:
        raise HTTPException(status_code=503, detail=f"IGDB auth: {e}")

    elapsed = (_dt.now() - started).total_seconds()
    return {
        "system": sys,
        "attempted": attempted,
        "succeeded": succeeded,
        "skipped": skipped,
        "failed": failed,
        # remaining_after_batch lets the JS loop know whether to keep
        # going or stop. count_unenriched_games is re-queried after
        # the batch (so successful enrichments drop out). When this
        # equals the next batch's attempted count, we'd be in a loop
        # — caller should compare to detect no-progress.
        "remaining_unenriched": io.count_unenriched_games(sys),
        "elapsed_s": round(elapsed, 1),
        "sample_failures": sample_failures,
    }


@router.get("/games/systems")
async def list_game_systems(request: Request):
    """List of game systems found on disk + per-system counts.

    Powers the Games landing page (one card per system: NES, SNES,
    Genesis, …). Returns: [{system, game_count, has_metadata_count,
    image_url}]. Sorted alphabetically.

    Player-side proxy: image_url comes from a directory scan of
    runtime/system_art/ which only exists on master (admin uploads
    land there). When this endpoint runs on a player the local scan
    finds nothing → null image_url → no banner. Forward the whole
    response to master so players inherit the admin's uploaded art
    (the same /runtime/system_art/{file} static route already
    proxies the bytes for any URL the response references).
    """
    from krevon.server.api._master_proxy import proxy_get_to_master_if_player
    proxied = await proxy_get_to_master_if_player(request)
    if proxied is not None:
        return proxied
    return LibraryIO().list_game_systems()


# ---------------------------------------------------------------------
# Per-system banner art — admin-uploaded image surfaced on the
# Games landing page card AND on the per-system detail page header.
# Files live at runtime/system_art/<slug>.<ext>; served via the
# /runtime/system_art/<filename> route in server.py (local
# first, master-proxy fallback so player boxes can render the
# banners without a per-box copy of the bytes).
#
# Recommended source dimensions: 1600 × 500 px (3.2:1 banner). The
# UI uses object-fit: cover for both the card view and the larger
# detail-page hero, so wider/shorter source crops cleanly to both
# surfaces. JPG / PNG / WebP accepted.
# ---------------------------------------------------------------------

_SYSTEM_ART_DIR = "runtime/system_art"
_SYSTEM_ART_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp")
_SYSTEM_ART_MAX_BYTES = 5 * 1024 * 1024  # 5 MB


def _safe_system_slug(system: str) -> str:
    """Reject anything that isn't a clean library system slug. The
    slug comes straight from the immediate subfolder name under
    library_roots.games (lowercase a-z 0-9 + dash/underscore in
    practice). We're conservative here — path-traversal sanitization
    matters because the slug becomes part of a filesystem path."""
    if not system:
        raise HTTPException(status_code=400, detail="system slug required")
    slug = system.lower().strip()
    if not slug or "/" in slug or "\\" in slug or ".." in slug:
        raise HTTPException(status_code=400, detail=f"bad system slug: {system!r}")
    # Allow alnum + dash + underscore + dot (some systems like
    # "atari2600" come through clean; "neo-geo" uses a dash).
    import re as _re
    if not _re.match(r"^[a-z0-9._-]+$", slug):
        raise HTTPException(status_code=400, detail=f"bad system slug: {system!r}")
    return slug


def _system_art_existing_path(slug: str):
    """Return the on-disk path of any existing art file for this
    slug, or None. Used to clean up before writing a new extension
    so we never leave two-extension orphans."""
    import os as _os
    if not _os.path.isdir(_SYSTEM_ART_DIR):
        return None
    for ext in _SYSTEM_ART_EXTENSIONS:
        candidate = _os.path.join(_SYSTEM_ART_DIR, f"{slug}{ext}")
        if _os.path.isfile(candidate):
            return candidate
    return None


@router.post("/games/system/{system}/image", dependencies=[Depends(require_admin)])
async def upload_system_image(system: str, request: Request):
    """Upload a banner image for one game system. Multipart form
    field name: 'file'. Saves to runtime/system_art/<slug>.<ext>,
    cleaning up any prior extension so the system has exactly one
    art file. Master-only. Returns the new image_url."""
    require_master()
    slug = _safe_system_slug(system)

    form = await request.form()
    upload = form.get("file")
    if upload is None or not hasattr(upload, "filename"):
        raise HTTPException(status_code=400, detail="No file uploaded (expected 'file' form field)")

    import os as _os
    ext = _os.path.splitext(upload.filename or "")[1].lower()
    if ext not in _SYSTEM_ART_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Only {', '.join(_SYSTEM_ART_EXTENSIONS)} accepted",
        )

    _os.makedirs(_SYSTEM_ART_DIR, exist_ok=True)
    target = _os.path.join(_SYSTEM_ART_DIR, f"{slug}{ext}")
    tmp = target + ".tmp"

    # Stream-with-cap: same pattern as ppv_upload_poster — abort the
    # moment we cross 5 MB, otherwise a malicious large upload OOMs
    # the master container before any size check runs.
    CHUNK = 64 * 1024
    bytes_written = 0
    try:
        with open(tmp, "wb") as f:
            while True:
                chunk = await upload.read(CHUNK)
                if not chunk:
                    break
                bytes_written += len(chunk)
                if bytes_written > _SYSTEM_ART_MAX_BYTES:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Image exceeds {_SYSTEM_ART_MAX_BYTES // (1024*1024)} MB limit",
                    )
                f.write(chunk)
    except HTTPException:
        try: _os.remove(tmp)
        except OSError: pass
        raise
    except Exception:
        try: _os.remove(tmp)
        except OSError: pass
        raise

    # Clean up any prior extension AFTER the new bytes are safely
    # written but BEFORE the rename, so we never end up with two
    # extension variants of the same slug. If the new ext matches
    # the prior, the os.replace below handles it atomically.
    prior = _system_art_existing_path(slug)
    if prior and _os.path.normpath(prior) != _os.path.normpath(target):
        try: _os.remove(prior)
        except OSError: pass

    _os.chmod(tmp, 0o644)
    _os.replace(tmp, target)

    return {"ok": True, "image_url": f"/runtime/system_art/{slug}{ext}"}


@router.delete("/games/system/{system}/image", dependencies=[Depends(require_admin)])
def delete_system_image(system: str):
    """Remove the banner image for this system. Master-only. 404 if
    no image was set."""
    require_master()
    slug = _safe_system_slug(system)
    existing = _system_art_existing_path(slug)
    if not existing:
        raise HTTPException(status_code=404, detail=f"No image set for system {slug!r}")
    import os as _os
    try:
        _os.remove(existing)
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"Could not remove: {e}")
    return {"ok": True, "removed": existing}


@router.get("/games/letters")
def list_games_letter_buckets(system: Optional[str] = None):
    """Distinct first-letter buckets that have at least one game.
    Optional ?system= filter constrains to a platform. Used to
    grey-out empty letters in the alphabet bar on the system detail
    page so users don't click "X" and see "no games."

    Returns: ["A", "B", "C", "M", "S", "#"]   (# = non-letter starts).
    """
    return LibraryIO().list_games_letter_buckets(system=system)


@router.get("/games")
def list_games(system: Optional[str] = None,
               offset: int = 0, limit: int = 50,
               search: Optional[str] = None,
               letter: Optional[str] = None,
               unmatched_only: bool = False):
    """Paginated list of games, optionally filtered by system, free-
    text search on title, starting-letter bucket, AND/OR "unmatched
    only" (image_url IS NULL — the master find-what-to-fix filter).
    All filters AND together. Each game carries IGDB enrichment
    fields if present.

    Query params:
      - system: lowercase platform slug ('nes', 'snes', 'genesis', …)
      - offset / limit: pagination
      - search: substring match on title
      - letter: 'A'..'Z' or '#' (non-letter starts)
      - unmatched_only: true → only games without IGDB cover art
    """
    return LibraryIO().list_games(
        system=system, offset=offset, limit=limit,
        search=search, letter=letter,
        unmatched_only=unmatched_only,
    )


@router.put("/movies/{entry_id}/ppv-available", dependencies=[Depends(require_admin)])
async def set_movie_ppv_available(entry_id: int, request: Request):
    """Toggle the per-movie PPV-rentable flag. Body: {"available": true|false}.
    Only movies (category='movies') can be flagged; the underlying
    UPDATE silently no-ops on non-movie rows as a defensive check.

    PPV station carousels + admin page read this flag; an unflagged
    movie stays in the library (scheduleable via programming overlay,
    etc) but doesn't appear as rentable. Default for newly-scanned
    movies is False — users opt in by clicking the checkbox on the
    Movies library page."""
    require_master()
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Body must be JSON object.")
    if not isinstance(body, dict) or "available" not in body:
        raise HTTPException(status_code=400, detail="Expected {\"available\": bool} body.")
    available = bool(body["available"])
    ok = LibraryIO().set_ppv_available(entry_id, available)
    if not ok:
        raise HTTPException(
            status_code=404,
            detail=f"No movie with id={entry_id} (or it isn't category=movies)",
        )
    return {"ok": True, "id": entry_id, "ppv_available": available}


@router.put("/tv-shows/{derived_tag}", dependencies=[Depends(require_admin)])
async def update_tv_show(derived_tag: str, request: Request):
    """Show-level edit. Updates propagate to every library row matching
    the tag. Whitelist: show_title, show_poster_url, description,
    tmdb_show_id. Empty strings clear the column.

    If the PUT body's tmdb_show_id differs from the DB's current
    value for this tag, the handler interprets it as "point this show
    at a different TMDB record" and does a full re-enrichment:
      1. Write the user's explicit fields (including new tmdb_show_id)
      2. Clear every TMDB-sourced column (show_title / show_poster_url
         / description / episode_title / episode_overview /
         episode_still_path / season_poster_url / metadata_*)
      3. Run enrich_library scoped to this derived_tag so show info +
         every episode row gets re-fetched from the new TMDB record
      4. Return counts for both steps so the UI can show "Saved — N
         episodes re-fetched from TMDB"
    """
    require_master()
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Body must be JSON object.")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Body must be JSON object.")

    io = LibraryIO()

    # Detect whether this edit points the show at a NEW tmdb record.
    # Look up the current value first so the refetch decision doesn't
    # depend on the client sending both old + new.
    detail = io.get_tv_show_detail(derived_tag)
    current_tmdb = None
    if detail and detail.get("tmdb_show_id") is not None:
        try:
            current_tmdb = int(detail["tmdb_show_id"])
        except (TypeError, ValueError):
            current_tmdb = None
    new_tmdb_raw = body.get("tmdb_show_id")
    new_tmdb = None
    if isinstance(new_tmdb_raw, int) and new_tmdb_raw > 0:
        new_tmdb = new_tmdb_raw
    elif isinstance(new_tmdb_raw, str) and new_tmdb_raw.strip().isdigit():
        new_tmdb = int(new_tmdb_raw.strip())
    should_refetch = (
        "tmdb_show_id" in body
        and new_tmdb is not None
        and new_tmdb != current_tmdb
    )

    # Manual genre override: the editor sends `genres` as a list of names.
    # Normalize → a validated JSON string (only real TV genres, deduped,
    # order-preserving) so the genre rails stay clean. An empty list is a
    # deliberate "no genres" (stored as "[]"), distinct from NULL/unset.
    if "genres" in body:
        import json as _json
        from krevon import tmdb_genres
        valid = {g.lower(): g for g in tmdb_genres.ALL_TV_GENRES}
        raw = body.get("genres")
        names = []
        if isinstance(raw, list):
            for g in raw:
                canon = valid.get(str(g).strip().lower()) if g is not None else None
                if canon and canon not in names:
                    names.append(canon)
        body["genres"] = _json.dumps(names)

    n = io.update_tv_show_fields(derived_tag, body)

    result: dict = {
        "ok": True,
        "rows_updated": n,
        "derived_tag": derived_tag,
        "refetched": False,
    }
    if not should_refetch:
        return result

    # User changed tmdb_show_id → clear stale TMDB cols (keeping the
    # just-written tmdb_show_id) and run the enricher for this tag.
    try:
        cleared = io.clear_tmdb_fields_for_tag(derived_tag)
    except Exception as e:
        # Non-fatal — the rows got the new tmdb_show_id, the hourly
        # enricher will eventually pick them up once something
        # clears the titles.
        result["refetch_error"] = f"clear_fields: See server logs for details."
        return result

    try:
        from krevon.library_enrich import enrich_library
        summary = enrich_library(category="shows", derived_tag=derived_tag)
    except Exception as e:
        result["refetch_error"] = f"enrich: See server logs for details."
        return result

    result["refetched"] = True
    result["cleared_rows"] = cleared
    result["refetch_summary"] = {
        "examined":             summary.get("total_examined", 0),
        "enriched":             summary.get("enriched", 0),
        "season_posters_added": summary.get("season_posters_added", 0),
        "show_posters_added":   summary.get("show_posters_added", 0),
        "errors":               summary.get("errors", []),
    }
    return result


@router.post("/tv-shows/{derived_tag}/refetch", dependencies=[Depends(require_admin)])
def refetch_tv_show(derived_tag: str):
    """Force a full TMDB re-fetch for an entire show without requiring
    the user to change the TMDB id. Used by the 'Refresh from TMDB'
    button on the TV Show detail page so users can re-populate show /
    episode fields (e.g. description) that weren't captured the first
    time around — same clear + enrich flow the id-change path uses."""
    require_master()
    io = LibraryIO()
    detail = io.get_tv_show_detail(derived_tag)
    if detail is None:
        raise HTTPException(status_code=404, detail=f"No TV show with tag '{derived_tag}'")

    cleared = io.clear_tmdb_fields_for_tag(derived_tag)
    try:
        from krevon.library_enrich import enrich_library
        summary = enrich_library(category="shows", derived_tag=derived_tag)
    except Exception:
        raise HTTPException(status_code=500, detail="Enrichment failed. See server logs.")
    return {
        "ok": True,
        "derived_tag": derived_tag,
        "cleared_rows": cleared,
        "refetch_summary": {
            "examined":             summary.get("total_examined", 0),
            "enriched":             summary.get("enriched", 0),
            "season_posters_added": summary.get("season_posters_added", 0),
            "show_posters_added":   summary.get("show_posters_added", 0),
            "errors":               summary.get("errors", []),
        },
    }


@router.get("/tv-shows/{derived_tag}/title-match/preview",
            dependencies=[Depends(require_admin)])
def title_match_preview(derived_tag: str):
    """Proposed filename-title → TMDB-episode mapping for a show whose
    numbering disagrees with TMDB (combined premieres, air-order vs
    production-order). Nothing is written — the detail page renders
    this as a confirm table. File numbering is never changed; only
    descriptive fields would move (2026-09-27)."""
    require_master()
    from krevon.episode_title_match import build_preview
    try:
        return build_preview(derived_tag)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/tv-shows/{derived_tag}/title-match/apply",
             dependencies=[Depends(require_admin)])
async def title_match_apply(derived_tag: str, request: Request):
    """Apply the operator-confirmed rows from the preview. Body:
    {"accept": [realpath, ...]}. Also flags the show as title-matched
    so future re-enrichments re-apply the alignment automatically."""
    require_master()
    try:
        body = await request.json()
    except Exception:
        body = {}
    if body.get("dismiss"):
        # Operator says the filenames use alternate titles ON PURPOSE
        # and the number-matched data is right — mode 'numbers' drops
        # the show from the ep-titles audit for good.
        from krevon.episode_title_match import set_title_mode
        set_title_mode(derived_tag, "numbers")
        return {"ok": True, "derived_tag": derived_tag,
                "dismissed": True}
    if body.get("lock_filenames"):
        # Operator declares the FILENAMES the source of truth for this
        # show (rips carry the original streaming source's names):
        # write them over the stored titles now, and re-assert them
        # after every future enrichment pass so a TMDB refresh can
        # never clobber them.
        from krevon.episode_title_match import (set_title_mode,
                                                apply_filename_authority)
        set_title_mode(derived_tag, "filename")
        result = apply_filename_authority(derived_tag)
        return {"ok": True, "locked": True, **result}
    accept = body.get("accept")
    if accept is not None and not isinstance(accept, list):
        raise HTTPException(status_code=400,
                            detail="accept must be a list of realpaths")
    from krevon.episode_title_match import SCORE_LOW, apply_matches
    try:
        # The operator's checkbox is the authority — anything they
        # accepted applies down to the LOW band, not just OK.
        result = apply_matches(derived_tag, accept_realpaths=accept,
                               min_score=SCORE_LOW)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, **result}


@router.get("/stats")
def library_stats():
    """Summary counts. Used by the admin page and as a quick health
    check after a rebuild.

    Adult-category rows are excluded from BOTH the total + the
    category breakdown — the regular library admin should never
    expose the adult silo's existence (count, category name, etc.).
    The gated /system/adult/library/entries endpoint is the only
    way to see those rows."""
    from krevon.library_io import LibraryIO as _LIO, ADULT_CATEGORY
    io = _LIO()
    from krevon.db_util import connect_db
    counts: dict = {}
    cat_counts: dict = {}
    with connect_db(io.db_path) as connection:
        cursor = connection.cursor()
        cursor.execute(
            "SELECT content_type, COUNT(*) FROM library_entries "
            "WHERE category != ? GROUP BY content_type",
            (ADULT_CATEGORY,),
        )
        for row in cursor.fetchall():
            counts[row[0]] = row[1]
        cursor.execute(
            "SELECT COALESCE(category, '(uncategorized)'), COUNT(*) "
            "FROM library_entries WHERE category != ? GROUP BY category",
            (ADULT_CATEGORY,),
        )
        for row in cursor.fetchall():
            cat_counts[row[0]] = row[1]
        cursor.execute(
            "SELECT COUNT(*) FROM library_entries WHERE category != ?",
            (ADULT_CATEGORY,),
        )
        total = cursor.fetchone()[0]
        cursor.close()
    return {"total": total, "by_content_type": counts, "by_category": cat_counts}


# --------------------------------------------------------------------
# Library scan
# --------------------------------------------------------------------


@router.get("/browse", dependencies=[Depends(require_admin)])
def browse_directory(path: str = "", files: int = 0,
                     extensions: str = ""):
    """List subdirectories under `path` so the admin UI can offer a
    directory picker for library_roots configuration. Without this,
    users have to guess container-side paths (e.g. `/app/media/...`)
    that bear no resemblance to their host docker-compose mounts.

    Defaults to a sensible parent when path is empty:
      - If `/app/media` exists (container deploy), browse that
      - Else fall back to the working directory's `catalog/`
      - Else fall back to `/`

    Restricted to directories. Symlinks ARE followed (intentional —
    `/app/media/movies` may symlink to `/app/media/Movies` etc).

    Output:
      {
        "path": <absolute resolved path of what was browsed>,
        "parent": <one level up, for breadcrumb up-navigation>,
        "is_root": <true if path is filesystem root>,
        "entries": [
          {"name": "...", "path": "...", "is_dir": true},
          ...
        ]
      }
    """
    import os as _os
    if not path:
        # Default: prefer the media folder (/app/media in the Docker
        # image), fall back to catalog/, then the filesystem root.
        from krevon.media_path import media_dir
        for candidate in (media_dir(), _os.path.abspath("catalog"),
                          _os.path.abspath(_os.sep)):
            if _os.path.isdir(candidate):
                path = candidate
                break
    abs_path = _os.path.abspath(path)
    if not _os.path.isdir(abs_path):
        raise HTTPException(status_code=404, detail=f"Not a directory: {abs_path}")

    # Optional file mode: when files=1, also include files in the
    # listing (with is_dir=false). `extensions` is a comma-separated
    # whitelist of allowed file extensions (e.g. ".png,.jpg") — when
    # present, files outside the whitelist are skipped. Used by the
    # station editor's image-list picker so users can click individual
    # image files in /app/runtime/guide_images/ etc.
    include_files = bool(files)
    ext_filter = None
    if extensions:
        ext_filter = {e.strip().lower() for e in extensions.split(",") if e.strip()}
        # Tolerate users passing "png" instead of ".png"
        ext_filter = {(e if e.startswith(".") else "." + e) for e in ext_filter}

    raw_entries = []
    try:
        for name in sorted(_os.listdir(abs_path), key=str.lower):
            if name.startswith("."):
                continue  # skip dotfiles + .tmdb_cache etc
            if name.startswith("@"):
                continue  # skip Synology metadata folders (@eaDir, @SynoEAStream)
            full = _os.path.join(abs_path, name)
            try:
                if _os.path.isdir(full):
                    raw_entries.append({
                        "name": name,
                        "path": full,
                        "realpath": _os.path.realpath(full),
                        "is_dir": True,
                    })
                elif include_files and _os.path.isfile(full):
                    if ext_filter is not None:
                        ext = _os.path.splitext(name)[1].lower()
                        if ext not in ext_filter:
                            continue
                    raw_entries.append({
                        "name": name,
                        "path": full,
                        "realpath": _os.path.realpath(full),
                        "is_dir": False,
                    })
            except OSError:
                continue  # broken symlink, perms — skip silently
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=f"Permission denied: {abs_path}: {e}")

    # Dedupe symlinks that point at a sibling. Docker-entrypoint
    # creates lowercase aliases (e.g. /app/media/shows lowercase path)
    # so users see both names in the picker — confusing. When two
    # entries resolve to the same realpath, prefer the one whose
    # basename matches the realpath's basename (the "real" folder
    # name) over the alias.
    by_realpath: dict = {}
    for e in raw_entries:
        existing = by_realpath.get(e["realpath"])
        if existing is None:
            by_realpath[e["realpath"]] = e
        else:
            real_basename = _os.path.basename(e["realpath"])
            # Prefer the entry whose listed name matches the real name
            if e["name"] == real_basename and existing["name"] != real_basename:
                by_realpath[e["realpath"]] = e
            # Otherwise keep what we have

    entries = [
        {"name": e["name"], "path": e["path"], "is_dir": e["is_dir"]}
        for e in sorted(by_realpath.values(), key=lambda x: x["name"].lower())
    ]

    parent = _os.path.dirname(abs_path)
    is_root = parent == abs_path  # at filesystem root
    return {
        "path": abs_path,
        "parent": parent if not is_root else abs_path,
        "is_root": is_root,
        "entries": entries,
    }


@router.get("/roots")
def get_library_roots():
    """Return the configured library_roots from main_config.json.
    Used by the admin UI to populate the roots editor.

    The 'adult' key (if configured) is filtered out — it lives in
    the same library_roots dict for storage convenience but its
    existence MUST NOT leak to the regular Library admin page.
    The gated /system/adult/config endpoint is the only way to read
    or write that key."""
    from krevon.station_manager import StationManager
    roots = dict(StationManager().server_conf.get("library_roots") or {})
    roots.pop("adult", None)
    return {"library_roots": roots}


@router.put("/roots", dependencies=[Depends(require_admin)])
async def put_library_roots(request: Request):
    """Update library_roots in main_config.json. Body:
        {"library_roots": {"shows": "/path", ...}}

    Atomically writes confs/main_config.json and reloads the server
    config so subsequent scans pick up the new mapping. Does NOT
    auto-trigger a rebuild — caller decides whether to follow up
    with POST /library/rebuild.
    """
    require_master()
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Body must be JSON object.")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Body must be JSON object.")
    new_roots = body.get("library_roots")
    if not isinstance(new_roots, dict):
        raise HTTPException(status_code=400,
                            detail="`library_roots` must be a {category: path} object.")
    # Sanity-check keys + values are strings
    for k, v in new_roots.items():
        if not isinstance(k, str) or not isinstance(v, str):
            raise HTTPException(status_code=400,
                                detail="library_roots keys and values must both be strings.")
    # Adult-silo guard: the regular library admin can't set / unset
    # the adult key. The gated /system/adult/library-root endpoint
    # is the only writer. Reject silently with 400 so a malicious
    # caller doesn't even get a confirmation that the key exists.
    if "adult" in new_roots:
        raise HTTPException(
            status_code=400,
            detail="`adult` is not a valid library_roots key here.",
        )

    # Process-wide locked atomic write via StationIO.update_main_config
    # (Second review 2026-05-13). Mutator preserves the adult
    # library_root if previously configured — admin's PUT payload
    # doesn't include it.
    replaced: dict = {}

    def _apply(current: dict) -> None:
        roots_in = dict(new_roots)
        existing_roots = (current.get("library_roots") or {})
        if not isinstance(existing_roots, dict):
            existing_roots = {}
        replaced.update(existing_roots)
        preserved_adult = existing_roots.get("adult")
        if preserved_adult:
            roots_in["adult"] = preserved_adult
        current["library_roots"] = roots_in

    try:
        from krevon.station_io import StationIO
        StationIO().update_main_config(_apply)
    except Exception as e:
        raise HTTPException(status_code=500, detail="Save failed. See server logs for details.")
    # The folders this save replaced: the next scan may let go of what
    # was in them (krevon/replaced_roots.py).
    try:
        from krevon import replaced_roots
        replaced.pop("adult", None)
        replaced_roots.record(replaced, new_roots)
    except Exception as e:  # noqa: BLE001
        _log.info("could not note the replaced library folders: %s", e)

    # Reload so subsequent calls (rebuild, search, migration) see
    # the new roots without a master restart. MUST call
    # load_main_config (rebuilds server_conf) — _reload_stations only
    # refreshes the station list and leaves server_conf stale, which
    # caused a long-running silent bug where PUTs wrote to disk but
    # the API process still saw the old values until restart.
    try:
        from krevon.station_manager import StationManager
        sm = StationManager()
        if hasattr(sm, "load_main_config"):
            sm.load_main_config()
        if hasattr(sm, "_reload_stations"):
            sm._reload_stations()
    except Exception as e:  # noqa: BLE001
        _log.warning("Config reload after library_roots edit failed: %s", e)

    return {"ok": True, "library_roots": new_roots}


@router.post("/enrich", dependencies=[Depends(require_admin)])
async def enrich_library(request: Request):
    """Run TMDB enrichment over unenriched library_entries rows
    (typically TV episodes lacking show_title / episode_title /
    overview / still_path).

    Body (all optional JSON):
      {
        "category": "shows",      // restrict to one category
        "limit":    100,          // cap rows per call
        "wait":     false         // default false; see below
      }

    **Default (V2): fire-and-forget.** Returns immediately with
    `{"started": true, "status_url": "/library/enrich/status"}`.
    The enrichment runs in a daemon thread and publishes
    incremental progress to a singleton clients poll. Mirrors the
    `/library/rebuild` pattern (commit cc3ae58). Resolves the
    pre-V2 issue seen on the prod cutover catch-up
    2026-05-02 where three concurrent /library/enrich calls made
    the portal unresponsive — each held the single uvicorn worker
    for ~5 minutes.

    **Compat mode: `wait=true`.** Block until enrichment finishes
    and return the full summary inline. Same `asyncio.to_thread`
    wrapping as before. Preserves the pre-V2 contract for any
    third-party caller that still expects the synchronous shape.

    Idempotent — re-runs with no unenriched rows are a cheap no-op.

    Concurrent-call behavior: if an enrich run is already in
    progress, returns HTTP 409 with detail + the status_url.

    This is the v1.5 replacement for the per-station
    `/catalogs/{station}/enrich` flow. It bridges the gap that
    broke the guide's NowShowing card after the universal-library
    cutover (catalog_entries was empty for migrated stations →
    legacy enricher had nothing to enrich → episode metadata
    stayed NULL forever).
    """
    require_master()
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    category = body.get("category") or None
    limit = body.get("limit")
    if limit is not None:
        try:
            limit = int(limit)
        except Exception:
            raise HTTPException(status_code=400, detail="`limit` must be int.")
    wait = bool(body.get("wait", False))

    from krevon import enrich_progress as _enrich_progress
    progress = _enrich_progress.get()
    snap = progress.snapshot()
    if snap.get("state") == "running":
        raise HTTPException(
            status_code=409,
            detail={
                "message": "A library enrichment is already running. Poll /library/enrich/status.",
                "status_url": "/library/enrich/status",
                "started_at": snap.get("started_at"),
                "trigger": snap.get("trigger"),
            },
        )

    from krevon.library_enrich import enrich_library as _do

    if wait:
        # Synchronous compat path. Same to_thread wrapping as
        # pre-V2 — the event loop stays free while TMDB calls + DB
        # writes happen on a worker thread.
        import asyncio
        try:
            summary = await asyncio.to_thread(
                _do, category=category, limit=limit, trigger="manual",
            )
        except Exception as e:  # noqa: BLE001
            _log.exception("Library enrichment failed: %s", e)
            try:
                progress.finish_run(error=repr(e))
            except Exception:
                pass
            raise HTTPException(status_code=500, detail="Enrichment failed. See server logs for details.")
        return summary

    # Fire-and-forget: spawn a daemon thread, return immediately.
    # Clients poll /library/enrich/status. asyncio.to_thread isn't
    # suitable here because awaiting it blocks the handler — we
    # need a true background thread that survives this request's
    # lifecycle.
    import threading

    def _run_async_enrich() -> None:
        try:
            summary = _do(category=category, limit=limit, trigger="manual")
        except Exception as e:  # noqa: BLE001
            _log.exception("Background library enrichment failed: %s", e)
            try:
                progress.finish_run(error=repr(e))
            except Exception:
                pass
            return
        _log.info(
            "Background library enrichment complete: examined=%d enriched=%d "
            "unchanged=%d errors=%d",
            summary.get("total_examined", 0), summary.get("enriched", 0),
            summary.get("unchanged", 0), len(summary.get("errors") or []),
        )

    t = threading.Thread(target=_run_async_enrich, name="krevon-enrich", daemon=True)
    t.start()
    return {
        "started": True,
        "status_url": "/library/enrich/status",
        "category": category,
        "limit": limit,
    }


@router.get("/enrich/status")
def enrich_status():
    """Return the current enrichment-progress snapshot.

    Open-read endpoint — no auth gate. Shape:
      {
        "state": "idle"|"running"|"done"|"error",
        "started_at": iso, "finished_at": iso,
        "category": str|null, "derived_tag": str|null, "limit": int|null,
        "total_examined": int, "processed": int,
        "enriched": int, "unchanged": int, "errors": int,
        "current_entry": str|null,        # last row's display title
        "last_event_at": iso,
        "summary": {...} | null,          # final summary on done
        "error": str | null,
        "trigger": "manual"|"agent"|"wizard"
      }

    Poll this every ~1.5s while state == "running". Same shape
    discipline as /library/rebuild/status so the same client widget
    can render either with minor field-name differences.
    """
    from krevon import enrich_progress as _enrich_progress
    return _enrich_progress.get().snapshot()


@router.post("/rebuild", dependencies=[Depends(require_admin)])
async def rebuild_library(request: Request):
    """Kick off a library rebuild in a background thread.

    Body (all optional JSON):
        {
          "prune_orphans": true,                  // default true
          "categories":    ["movies", "shows"], // default: all roots
          "wait":          false                  // default false; see below
        }

    With `categories` set, the scan is scoped to those library_roots
    keys only — useful when the user just dropped a movie in and
    doesn't want to wait for a full TV-shows re-scan. Orphan prune
    is automatically scoped to the same set so partial scans never
    wipe rows from categories they didn't visit.

    **Default (V2): fire-and-forget.** Returns immediately with
    `{"started": true, "status_url": "/library/rebuild/status"}`.
    The scan runs in a daemon thread and publishes incremental
    progress to a singleton the wizard's post-submit screen + the
    library admin page poll. This is what V2's progress UI consumes.

    **Compat mode: `wait=true`.** Block until the scan finishes and
    return the full summary inline. Preserves the pre-V2 contract
    for any caller that still expects the synchronous shape; we
    don't currently ship one but third-party scripts in user repos
    might. Same `asyncio.to_thread` wrapping as before.

    Concurrent-call behavior: if a scan is already running, returns
    HTTP 409 with detail explaining + the same status_url. This
    prevents two manual rebuilds from racing each other; the
    background hourly agent + manual rebuild can't overlap because
    the singleton coalesces (last writer wins).
    """
    require_master()
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    prune_orphans = bool(body.get("prune_orphans", True))
    categories = body.get("categories")
    if categories is not None:
        if not isinstance(categories, list) or not all(isinstance(c, str) for c in categories):
            raise HTTPException(
                status_code=400,
                detail="`categories` must be a list of strings.",
            )
    wait = bool(body.get("wait", False))
    # `force=true` bypasses the incremental fast-path: every file gets
    # full ffprobe/NFO/sidecar/ID3 read regardless of whether its
    # size+mtime matched the cached values. Use when sidecar files
    # (.nfo, poster.jpg) were edited and need to be re-read — the
    # incremental path only detects main-file changes. Default false:
    # operators want fast scans, full rebuild stays available on
    # demand. Pass through both code paths (sync `wait=true` and
    # background daemon).
    force = bool(body.get("force", False))

    from krevon import scan_progress as _scan_progress
    progress = _scan_progress.get()
    snap = progress.snapshot()
    if snap.get("state") == "running":
        raise HTTPException(
            status_code=409,
            detail={
                "message": "A library scan is already running. Poll /library/rebuild/status.",
                "status_url": "/library/rebuild/status",
                "started_at": snap.get("started_at"),
                "trigger": snap.get("trigger"),
            },
        )

    if wait:
        # Synchronous compat path. Same code as before, plus the
        # post-scan TV enrichment that's been here since 2026-05-01.
        from krevon.library_scanner import LibraryScanner
        import asyncio
        try:
            summary = await asyncio.to_thread(
                lambda: LibraryScanner().scan(prune_orphans=prune_orphans,
                                              categories=categories,
                                              progress_trigger="manual",
                                              force=force),
            )
        except Exception as e:  # noqa: BLE001
            _log.exception("Library rebuild failed: %s", e)
            try:
                progress.finish_scan(error=repr(e))
            except Exception:
                pass
            raise HTTPException(status_code=500, detail="Library rebuild failed. See server logs for details.")
        _maybe_run_tv_enrichment(summary, categories)
        _log.info(
            "Library rebuild complete: total=%s added=%s updated=%s "
            "skipped=%s failed=%s orphans_deleted=%s",
            summary.get("total_entries"), summary.get("added"),
            summary.get("updated"), summary.get("skipped"),
            len(summary.get("failed", [])), summary.get("orphans_deleted"),
        )
        return summary

    # Fire-and-forget: start the scan in a daemon thread. The
    # progress singleton tracks state; clients poll
    # /library/rebuild/status. Important: we DON'T await the thread
    # — the HTTP response returns the moment the thread is spawned,
    # not when the scan finishes. asyncio.to_thread isn't suitable
    # here because awaiting it blocks the handler.
    import threading

    def _run_async_scan() -> None:
        from krevon.library_scanner import LibraryScanner
        try:
            summary = LibraryScanner().scan(prune_orphans=prune_orphans,
                                            categories=categories,
                                            progress_trigger="manual",
                                            force=force)
        except Exception as e:  # noqa: BLE001
            _log.exception("Background library rebuild failed: %s", e)
            try:
                progress.finish_scan(error=repr(e))
            except Exception:
                pass
            return
        _log.info(
            "Background library rebuild complete: total=%s added=%s updated=%s "
            "skipped=%s failed=%s orphans_deleted=%s",
            summary.get("total_entries"), summary.get("added"),
            summary.get("updated"), summary.get("skipped"),
            len(summary.get("failed", [])), summary.get("orphans_deleted"),
        )
        try:
            _maybe_run_tv_enrichment(summary, categories)
        except Exception as e:  # noqa: BLE001
            _log.warning("Post-rebuild TV enrichment failed (non-fatal): %s", e)

    t = threading.Thread(target=_run_async_scan, name="krevon-rebuild", daemon=True)
    t.start()
    return {
        "started": True,
        "status_url": "/library/rebuild/status",
        "categories": categories,
    }


def _maybe_run_tv_enrichment(summary: dict, categories) -> None:
    """Run the same TV-show enrichment the hourly agent runs after a
    scan tick. Mutates `summary` in place by attaching a
    `tv_enrichment` block. No-op if disabled / out of scope / nothing
    to enrich. Extracted so both the wait=true path and the
    background path share one implementation."""
    try:
        if categories is None or "shows" in categories:
            from krevon.station_manager import StationManager
            srv = StationManager().server_conf or {}
            if bool(srv.get("library_live_tmdb_enabled", True)):
                budget = int(srv.get("library_live_tmdb_budget_per_scan", 100) or 0)
                if budget > 0:
                    from krevon.library_io import LibraryIO
                    if LibraryIO().list_unenriched_features(category="shows"):
                        from krevon.library_enrich import enrich_library
                        er = enrich_library(category="shows", limit=budget)
                        summary["tv_enrichment"] = {
                            "examined": er.get("total_examined"),
                            "enriched": er.get("enriched"),
                            "season_posters_added": er.get("season_posters_added"),
                            "errors": len(er.get("errors") or []),
                        }
    except Exception as e:  # noqa: BLE001
        _log.warning("TV enrichment after rebuild failed (non-fatal): %s", e)


@router.get("/rebuild/status")
def rebuild_status():
    """Return the current scan-progress snapshot.

    Open-read endpoint — no auth gate. The shape:

      {
        "state": "idle" | "running" | "done" | "error",
        "started_at":  "...iso8601...",
        "finished_at": "...iso8601...",
        "current_category": "shows",
        "categories_total": ["shows","movies","commercials",...],
        "categories_done":  ["commercials","bumps"],
        "files_per_category": {"shows": 412, "movies": 88, ...},
        "total_files": 500,
        "last_file": "/app/media/shows/Friends/.../episode.mkv",
        "last_event_at": "...iso8601...",
        "summary": {...},      # populated on done
        "error":   "...",       # populated on error
        "trigger": "manual" | "agent" | "wizard"
      }

    Designed for poll-every-1s usage. The wizard's post-submit
    screen and the library admin page's Rebuild button both consume
    this. Returned even when state=idle (with empty fields) so the
    UI can render a quiescent state without special-casing 404s.
    """
    from krevon import scan_progress as _scan_progress
    return _scan_progress.get().snapshot()


# --------------------------------------------------------------------
# Chapter detection (commercial break points)
# --------------------------------------------------------------------
#
# Three layers of chapter info exist for any given video:
#
#   * intrinsic       — embedded chapters parsed via ffprobe -show_chapters.
#                       Highest trust (a human chose them at encode time).
#   * derived         — auto-detected via signal analysis (black + silence
#                       + scene). See krevon/chapter_detector.py.
#   * manual_override — operator hit "Override with Derived" in the edit
#                       modal because they didn't like the intrinsic
#                       placement. Protected from bulk re-detect.
#
# The schedule generator reads from the same `chapter_points` table
# regardless of source, so all three populate the same cache.


@router.post("/chapters/detect", dependencies=[Depends(require_admin)])
async def chapters_detect(request: Request):
    """Kick off a bulk chapter-detection pass in a background thread.

    Body (all optional JSON):
        {
          "force":      false,                  // default false
          "categories": ["shows", "movies"]     // default: both
        }

    With ``force=true`` we re-derive any row whose ``source='derived'``
    — useful after tuning thresholds. ``intrinsic`` and ``manual_override``
    rows are always preserved (operator-trusted data).

    ``categories`` lets the operator scope a pass — e.g. ``['shows']`` to
    quickly catch up TV episodes without burning hours on movie
    derivation. Anything outside the supported set
    (``shows``/``movies``) is silently dropped.

    Returns 409 if a pass is already running. Otherwise 200 with the
    poll URL.
    """
    require_master()
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    force = bool(body.get("force", False))

    cats = body.get("categories")
    if cats is not None:
        if not isinstance(cats, list) or not all(isinstance(c, str) for c in cats):
            raise HTTPException(
                status_code=400,
                detail="`categories` must be a list of strings if provided.",
            )

    from krevon import chapter_progress as _cp
    snap = _cp.get().snapshot()
    if snap.get("state") == "running":
        raise HTTPException(
            status_code=409,
            detail={
                "message": "A chapter-detection pass is already running.",
                "status_url": "/library/chapters/detect/status",
                "started_at": snap.get("started_at"),
                "trigger": snap.get("trigger"),
            },
        )

    from krevon import chapter_worker
    trigger = "manual_force" if force else "manual"
    started = chapter_worker.run_pass_async(
        force=force,
        trigger=trigger,
        categories=cats,
    )
    return {
        "started": bool(started),
        "force": force,
        "categories": cats,
        "status_url": "/library/chapters/detect/status",
    }


@router.post("/chapters/detect/cancel", dependencies=[Depends(require_admin)])
def chapters_detect_cancel():
    """Operator-initiated cancel for the active chapter-detection pass.

    Sets the cancel flag on the progress singleton; the worker checks
    between files and exits cleanly at the next boundary (typically a
    few seconds, bounded by the length of the in-flight file's ffmpeg
    pass). Files already processed keep their results; the rest stay
    queued for the next run.

    Returns 200 with `{cancelled: true}` if a pass was actually running,
    `{cancelled: false, reason: ...}` otherwise (no pass to cancel).
    """
    require_master()
    from krevon import chapter_progress as _cp
    ok = _cp.get().request_cancel()
    if not ok:
        return {"cancelled": False, "reason": "no pass currently running"}
    return {"cancelled": True}


@router.get("/chapters/detect/status")
def chapters_detect_status():
    """Snapshot of the chapter-derivation progress singleton.

    Open-read (matches /library/rebuild/status). Shape mirrors that
    endpoint — `state`, counters, current/last file, summary, etc.
    """
    from krevon import chapter_progress as _cp
    return _cp.get().snapshot()


@router.get("/chapters/stats")
def chapters_stats():
    """Counts for the library admin chapter card.

    Returns the source breakdown across shows + movies plus the
    `unscanned` count (target files without any chapter row yet).
    """
    from krevon import chapter_worker
    return chapter_worker.stats()


@router.get("/chapters/by-realpath")
def chapters_by_realpath(realpath: str):
    """Fetch the cached chapter record for one file. Returns 404 if
    the file isn't a target (not shows/movies) or has never been
    scanned. The edit modal uses this to render the Chapters section.
    """
    if not realpath:
        raise HTTPException(status_code=400, detail="realpath required")
    from krevon import chapter_worker
    rec = chapter_worker._read_record(realpath)
    if rec is None:
        return {
            "realpath": realpath,
            "source": None,
            "points": [],
            "last_updated": None,
        }
    # Stringify last_updated for JSON safety
    lu = rec.get("last_updated")
    return {
        "realpath": realpath,
        "source": rec.get("source"),
        "points": rec.get("points") or [],
        "last_updated": str(lu) if lu else None,
    }


@router.post("/chapters/override", dependencies=[Depends(require_admin)])
async def chapters_override(request: Request):
    """Replace a file's chapters with freshly-derived ones, marked
    ``source='manual_override'`` so future bulk re-detect leaves them
    alone. Used by the "Override with Derived" button in the edit
    modal — for files where the operator doesn't like the intrinsic
    chapter placement.

    Body: ``{"realpath": "/abs/path"}``.

    This call is synchronous because it's a single-file operation
    (couple seconds at most). Returns the new record.
    """
    require_master()
    try:
        body = await request.json()
    except Exception:
        body = {}
    realpath = (body or {}).get("realpath")
    if not realpath or not isinstance(realpath, str):
        raise HTTPException(status_code=400, detail="realpath required")

    from krevon import chapter_worker
    rec = chapter_worker.derive_one(realpath, override_intrinsic=True)
    if rec is None:
        raise HTTPException(
            status_code=500,
            detail="Override failed; check server logs for ffmpeg / file errors.",
        )
    return {
        "realpath": realpath,
        "source": rec.get("source"),
        "points": rec.get("points") or [],
        "last_updated": str(rec.get("last_updated")) if rec.get("last_updated") else None,
    }


@router.post("/chapters/reset-intrinsic", dependencies=[Depends(require_admin)])
async def chapters_reset_intrinsic(request: Request):
    """Re-probe and store intrinsic chapters, overwriting whatever's
    cached. Used by "Reset to Intrinsic" — restores trust in the
    embedded chapters even if a previous override replaced them.

    Body: ``{"realpath": "/abs/path"}``.
    """
    require_master()
    try:
        body = await request.json()
    except Exception:
        body = {}
    realpath = (body or {}).get("realpath")
    if not realpath or not isinstance(realpath, str):
        raise HTTPException(status_code=400, detail="realpath required")

    from krevon import chapter_worker
    rec = chapter_worker.reset_to_intrinsic(realpath)
    if rec is None:
        raise HTTPException(status_code=500, detail="Reset failed; check server logs.")
    return {
        "realpath": realpath,
        "source": rec.get("source"),
        "points": rec.get("points") or [],
        "last_updated": str(rec.get("last_updated")) if rec.get("last_updated") else None,
    }


# --------------------------------------------------------------------
# Library entries — write endpoints (admin metadata page)
# --------------------------------------------------------------------
#
# These power the new /static/library_metadata.html admin page. They
# operate on a single library_entries row keyed by realpath (the row
# identity in the universal library — `id` is unstable across
# reset+rebuild cycles).
#
# All write endpoints require master role. Reads above stay open so
# the page renders cleanly via player-side proxies if/when that
# becomes useful.


_log_md = logging.getLogger("Krevon.library_metadata_api")


def _require_existing_row(realpath: str) -> dict:
    if not realpath or not isinstance(realpath, str):
        raise HTTPException(status_code=400, detail="realpath (string) is required")
    row = LibraryIO().get_entry_by_realpath(realpath)
    if row is None:
        raise HTTPException(
            status_code=404,
            detail=f"No library entry for realpath {realpath!r}",
        )
    return row


@router.put("/entries/metadata", dependencies=[Depends(require_admin)])
async def update_entry_metadata(request: Request):
    """Update editable fields on a single library entry.

    Body (JSON):
      {
        "realpath": "/app/media/Movies/Foo.mp4",
        "fields": {
          "title":            "Foo",            // movie/universal
          "release_year":     "1999",
          "description":      "...",
          "image_url":        "https://...",
          "derived_tag":      "Foo",            // re-tag in place
          "show_title":       "Show",           // TV episode
          "season_number":    1,
          "episode_number":   3,
          "episode_title":    "Pilot",
          "episode_overview": "...",
          "episode_air_date": "1985-09-14",
          "episode_still_path": "https://...",
          "tmdb_show_id":     12345
        }
      }

    Only fields the user supplies get touched; any column not in the
    body is left alone. Empty-string values become NULL (lets the
    page's "clear field" UX work). Stamps metadata_source='manual' +
    metadata_fetched_at=now() automatically when the user touches
    any TMDB-shaped field, so the source chip in the UI is honest.
    """
    require_master()
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Body must be JSON object.")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Body must be JSON object.")
    realpath = body.get("realpath")
    fields = body.get("fields")
    if not isinstance(fields, dict):
        raise HTTPException(status_code=400, detail="`fields` must be a JSON object.")

    _require_existing_row(realpath)

    # Auto-stamp source/fetched_at if any TMDB-shaped field was edited.
    tmdb_shape = {
        "show_title", "season_number", "episode_number", "episode_title",
        "episode_overview", "episode_air_date", "episode_still_path",
        "tmdb_show_id", "description", "release_year", "image_url",
        "movie_backdrop_path",
    }
    if any(k in fields for k in tmdb_shape) and "metadata_source" not in fields:
        from datetime import datetime as _dt
        fields["metadata_source"] = "manual"
        fields["metadata_fetched_at"] = _dt.now().isoformat(timespec="seconds")

    affected = LibraryIO().update_entry_fields(realpath, fields)
    if not affected:
        # No allowed columns were sent. 200 with affected=0 lets the
        # client know to surface "nothing to save" rather than crashing.
        return {"ok": True, "affected": 0, "realpath": realpath}

    if fields.get("metadata_source") == "manual":
        try:
            from krevon.episode_nfo import sync as _nfo_sync
            _nfo_sync(realpath=realpath)
        except Exception as e:  # noqa: BLE001
            _log.warning("episode nfo write failed for %s: %s", realpath, e)

    # Re-read so the response carries the canonical post-save row
    # (the page swaps its row state from this).
    updated = LibraryIO().get_entry_by_realpath(realpath)
    return {"ok": True, "affected": affected, "entry": updated}


@router.delete("/entries/metadata", dependencies=[Depends(require_admin)])
def clear_entry_metadata(realpath: str):
    """Reset a library entry's user-editable + TMDB metadata to NULL.

    The next library scan / TMDB resync repopulates from local
    sources (NFO, sibling poster, TMDB cache, then live TMDB if the
    scanner's bounded fetch is enabled). Title is reset to a
    basename-cleanup placeholder because the schema requires
    NOT NULL — the next scan replaces it cleanly.
    """
    require_master()
    _require_existing_row(realpath)
    affected = LibraryIO().clear_entry_metadata(realpath)
    return {"ok": True, "affected": affected, "realpath": realpath}


def _resolve_genre_names(helper, data: dict) -> list:
    """Convert a TMDB search/movie payload into a list of genre name
    strings. Prefers the `genre_ids` the search endpoint already
    returns (zero extra API calls); falls back to a /movie/{id}
    details lookup if the search row lacked ids. Mirrors the
    genre_backfill_agent's resolution so a hand-picked match
    populates the same genres a filename auto-match would."""
    try:
        from krevon import tmdb_genres
    except Exception:
        return []
    gids = data.get("genre_ids") if isinstance(data, dict) else None
    if gids:
        return tmdb_genres.genre_names_for_ids(gids, kind="movie")
    tmdb_id = data.get("tmdb_id") if isinstance(data, dict) else None
    if tmdb_id:
        try:
            details = helper.get_movie_details(int(tmdb_id))
        except Exception:
            details = None
        if details:
            return tmdb_genres.genre_names_from_detail(details.get("genres"))
    return []


@router.post("/entries/refetch-movie", dependencies=[Depends(require_admin)])
async def refetch_movie(request: Request):
    """Run a live TMDB /search/movie call for a single library row
    and return the result as a PREVIEW. Does NOT auto-save — the
    admin page uses the preview to populate the form fields and
    waits for the user to hit Save.

    Body (JSON):
      {
        "realpath": "/app/media/Movies/Foo.mp4",
        "query":    "Foo",        // optional; defaults to basename
        "year":     1999          // optional override
      }

    The TMDB cache file is warmed as a side-effect of the search
    helper, so even a "preview, then cancel" interaction leaves
    cached data behind for the next scanner tick to pick up.
    """
    require_master()
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Body must be JSON object.")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Body must be JSON object.")
    realpath = body.get("realpath")
    row = _require_existing_row(realpath)

    import os as _os
    base_name = _os.path.splitext(_os.path.basename(realpath))[0]
    query = (body.get("query") or base_name).strip()
    year = body.get("year")

    try:
        from krevon.server.api.tmdb_helper import get_tmdb_helper
        helper = get_tmdb_helper()
    except Exception as e:
        raise HTTPException(status_code=500, detail="TMDB helper unavailable. See server logs for details.")
    if not helper or not helper.is_configured():
        raise HTTPException(
            status_code=400,
            detail="TMDB API key is not configured. Add tmdb_api_key in main_config.",
        )

    # Use the multi-search variant when we have an explicit query (so
    # the user can disambiguate) and only fall back to the auto-match
    # search when no query was given. search_multi doesn't write the
    # cache; search_movie does — so the bare-call path also seeds the
    # cache for future scanner ticks.
    try:
        if body.get("query"):
            results = helper.search_movies_multi(query=query,
                                                 year=year,
                                                 limit=10) or []
            # Attach resolved genre names so a hand-picked match
            # populates the editor's genre toggles, exactly like a
            # filename auto-match does (D.4 follow-up).
            for r in results:
                r["genres"] = _resolve_genre_names(helper, r)
            return {
                "ok": True,
                "preview": None,
                "results": results,
                "realpath": realpath,
                "row": row,
            }
        else:
            data = helper.search_movie(base_name)
    except Exception as e:
        raise HTTPException(status_code=500, detail="TMDB search failed. See server logs for details.")

    if not data:
        return {
            "ok": True,
            "preview": None,
            "results": [],
            "realpath": realpath,
            "row": row,
        }

    rd = data.get("release_date") or ""
    bp = data.get("backdrop_path") or None
    if bp:
        from krevon.server.api.tmdb_helper import TMDB_IMAGE_BASE_URL
        backdrop_url = f"{TMDB_IMAGE_BASE_URL}{bp}"
    else:
        backdrop_url = None
    preview = {
        "title":               data.get("title"),
        "release_year":        rd[:4] if rd else None,
        "description":         data.get("overview") or None,
        "image_url":           data.get("poster_url") or None,
        "movie_backdrop_path": backdrop_url,
        "tmdb_id":             data.get("tmdb_id"),
        "genres":              _resolve_genre_names(helper, data),
    }
    return {
        "ok": True,
        "preview": preview,
        "results": [],
        "realpath": realpath,
        "row": row,
    }


@router.post("/entries/refetch-tv", dependencies=[Depends(require_admin)])
async def refetch_tv(request: Request):
    """Run a live TMDB show+episode lookup for a single library row
    and return the result as a PREVIEW. Mirrors the per-station
    /catalogs/.../entry/{dbid}/refetch endpoint but addresses by
    realpath and writes through library_io.

    Body (JSON):
      {
        "realpath":     "/app/media/TV Shows/Show/S01E03.mp4",
        "tmdb_show_id": 12345,
        "season":       1,
        "episode":      3
      }
    """
    require_master()
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Body must be JSON object.")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Body must be JSON object.")
    realpath = body.get("realpath")
    _require_existing_row(realpath)

    try:
        show_id = int(body.get("tmdb_show_id"))
        season = int(body.get("season"))
        episode = int(body.get("episode"))
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=400,
            detail="tmdb_show_id, season, episode are all required ints.",
        )

    # Same client + episode-fetch contract the per-station catalog
    # refetch endpoint uses (see catalogs.refetch_entry_metadata).
    try:
        from krevon.station_manager import StationManager
        from krevon.metadata.tmdb_client import make_tmdb_client_from_server_conf
    except Exception as e:
        raise HTTPException(status_code=500, detail="TMDB client unavailable. See server logs for details.")
    server_conf = StationManager().server_conf
    if not server_conf.get("tmdb_api_key"):
        raise HTTPException(
            status_code=400,
            detail="TMDB is not configured (no tmdb_api_key in main_config.json).",
        )
    client = make_tmdb_client_from_server_conf(server_conf)

    try:
        episode_data = client.get_episode(show_id, season, episode)
    except Exception as e:
        raise HTTPException(status_code=500, detail="TMDB episode fetch failed. See server logs for details.")
    if episode_data is None:
        raise HTTPException(
            status_code=404,
            detail=(
                f"TMDB had no match for show_id={show_id} "
                f"s{season}e{episode}. Check the show ID at "
                f"themoviedb.org/tv/{show_id}."
            ),
        )

    # TMDB's per-episode endpoint doesn't include the show name or
    # season-level poster — pull both via a couple of direct calls
    # so the refetch preview is complete and the Save flow can
    # populate season_poster_url in one shot (matches what the
    # auto-enrich agent does).
    # Both calls below run inside async refetch_tv. Wrapping each in
    # asyncio.to_thread keeps the uvicorn event loop free during
    # the TMDB roundtrips (otherwise concurrent admin requests stall).
    show_name = None
    season_poster_url = None
    try:
        import requests
        import asyncio as _asyncio
        r = await _asyncio.to_thread(
            requests.get,
            f"https://api.themoviedb.org/3/tv/{show_id}",
            params={"api_key": server_conf.get("tmdb_api_key"), "language": "en-US"},
            timeout=6,
        )
        if r.ok:
            show_name = (r.json() or {}).get("name")
    except Exception:
        pass
    try:
        import requests
        import asyncio as _asyncio
        r2 = await _asyncio.to_thread(
            requests.get,
            f"https://api.themoviedb.org/3/tv/{show_id}/season/{season}",
            params={"api_key": server_conf.get("tmdb_api_key"), "language": "en-US"},
            timeout=6,
        )
        if r2.ok:
            poster_path = (r2.json() or {}).get("poster_path")
            if poster_path:
                season_poster_url = f"https://image.tmdb.org/t/p/w500{poster_path}"
    except Exception:
        pass

    preview = {
        "show_title":         show_name,
        "season_number":      episode_data.season_number,
        "episode_number":     episode_data.episode_number,
        "episode_title":      episode_data.name,
        "episode_overview":   episode_data.overview,
        "episode_air_date":   episode_data.air_date,
        "episode_still_path": episode_data.still_path,
        "season_poster_url":  season_poster_url,
        "tmdb_show_id":       show_id,
    }
    return {"ok": True, "preview": preview, "realpath": realpath}


# --------------------------------------------------------------------
# Poster upload + serve (parity with PPV's upload-poster / /ppv/image)
# --------------------------------------------------------------------
#
# The library metadata page needs to accept user-uploaded posters —
# some files genuinely don't have a TMDB match, or the user has a
# better poster they want to pin. PPV already had this affordance
# keyed by (channel, filename). The library version is keyed by
# realpath so it works uniformly for movies AND TV episodes AND
# specials, on any standard station.
#
# On upload: sibling `{basename}.{ext}` is written alongside the
# video file (same convention the scanner already looks for), other-
# extension sibling posters are removed to avoid which-one-wins
# ambiguity, and library_entries.image_url is rewritten to a
# /library/poster URL that serves the file straight back.

_LIBRARY_POSTER_EXTS = (".jpg", ".jpeg", ".png")
_LIBRARY_POSTER_MAX_BYTES = 10 * 1024 * 1024  # 10 MB cap, same as PPV


def _poster_siblings(realpath: str) -> list[str]:
    """Existing sibling poster paths (any of jpg/jpeg/png) for a realpath."""
    import os as _os
    base = _os.path.splitext(realpath)[0]
    return [p for p in (base + ext for ext in _LIBRARY_POSTER_EXTS) if _os.path.exists(p)]


def _remove_poster_siblings(realpath: str) -> list[str]:
    """Delete every sibling poster; return the list that got removed."""
    import os as _os
    removed = []
    for p in _poster_siblings(realpath):
        try:
            _os.remove(p)
            removed.append(p)
        except OSError:
            continue
    return removed


@router.post("/entries/upload-poster", dependencies=[Depends(require_admin)])
async def upload_poster(request: Request):
    """Save a user-uploaded image alongside a library entry's video.

    Multipart form: field `file` is the image; field `realpath` is the
    target library entry's realpath. On success, the sibling poster
    replaces any existing one (other-extension posters are removed so
    only one "canonical" poster exists per video) and
    library_entries.image_url is rewritten to
    `/library/poster?realpath=<realpath>`.

    Size-capped at 10 MB, extension-whitelisted to .jpg/.jpeg/.png.
    """
    require_master()
    import os as _os

    form = await request.form()
    realpath = (form.get("realpath") or "").strip()
    upload = form.get("file")
    if not realpath:
        raise HTTPException(status_code=400, detail="realpath is required (form field).")
    if upload is None or not hasattr(upload, "filename"):
        raise HTTPException(status_code=400, detail="No file uploaded (expected 'file' form field).")

    row = LibraryIO().get_entry_by_realpath(realpath)
    if row is None:
        raise HTTPException(status_code=404, detail=f"No library entry for realpath {realpath!r}")
    if not _os.path.exists(realpath):
        raise HTTPException(
            status_code=400,
            detail=f"The library entry's file is no longer on disk: {realpath}",
        )

    ext = _os.path.splitext(upload.filename)[1].lower()
    if ext not in _LIBRARY_POSTER_EXTS:
        raise HTTPException(
            status_code=400,
            detail=f"Only {', '.join(_LIBRARY_POSTER_EXTS)} accepted (got {ext!r}).",
        )

    # Stream to a .tmp sibling with a running byte cap so a malicious
    # 1 GB upload can't OOM the master. Same approach as PPV upload.
    base = _os.path.splitext(realpath)[0]
    image_path = base + ext
    tmp = image_path + ".tmp"
    written = 0
    CHUNK = 64 * 1024
    try:
        with open(tmp, "wb") as f:
            while True:
                chunk = await upload.read(CHUNK)
                if not chunk:
                    break
                written += len(chunk)
                if written > _LIBRARY_POSTER_MAX_BYTES:
                    raise HTTPException(
                        status_code=400,
                        detail="Image exceeds 10 MB limit.",
                    )
                f.write(chunk)
    except HTTPException:
        try: _os.remove(tmp)
        except OSError: pass
        raise
    except Exception as e:
        try: _os.remove(tmp)
        except OSError: pass
        raise HTTPException(status_code=500, detail="Poster save failed. See server logs for details.")

    # Remove other-extension posters AFTER the size check, so a
    # rejected upload doesn't wipe a valid existing poster.
    _remove_poster_siblings(realpath)

    try:
        _os.chmod(tmp, 0o644)
    except OSError:
        pass
    _os.replace(tmp, image_path)

    # Point image_url at our serve endpoint so the library metadata
    # page (and any other consumer) gets the uploaded file back.
    # URL-encode the realpath: shows like "Billy & Mandy" or "Charlie's
    # Angels" or anything with spaces/?/# in the path produced broken
    # URLs that the browser silently mis-parsed.
    image_url = f"/library/poster?realpath={_url_quote(realpath, safe='')}"
    LibraryIO().update_entry_fields(realpath, {"image_url": image_url})

    return {
        "ok": True,
        "realpath": realpath,
        "image_path": image_path,
        "image_url": image_url,
        "bytes": written,
    }


@router.get("/poster")
def get_poster(realpath: str):
    """Stream the sibling poster for a library entry's video.

    Looks for `{basename}.jpg`, `.jpeg`, `.png` next to `realpath`
    and returns whichever exists. 404 if none is present or the
    library row doesn't exist.
    """
    import os as _os
    from fastapi.responses import FileResponse

    row = LibraryIO().get_entry_by_realpath(realpath)
    if row is None:
        raise HTTPException(status_code=404, detail=f"No library entry for realpath {realpath!r}")

    siblings = _poster_siblings(realpath)
    if not siblings:
        raise HTTPException(status_code=404, detail="No local poster for this entry.")
    path = siblings[0]
    # Content-type from extension — keep it simple.
    ext = _os.path.splitext(path)[1].lower()
    media_type = "image/jpeg" if ext in (".jpg", ".jpeg") else "image/png"
    return FileResponse(path, media_type=media_type)


@router.delete("/entries/poster", dependencies=[Depends(require_admin)])
def delete_poster(realpath: str):
    """Remove every sibling poster for a library entry + null out its
    image_url. Used by the 'Remove uploaded poster' action in the
    metadata editor. The next scan / TMDB refetch can repopulate the
    image_url with a TMDB CDN URL."""
    require_master()
    row = LibraryIO().get_entry_by_realpath(realpath)
    if row is None:
        raise HTTPException(status_code=404, detail=f"No library entry for realpath {realpath!r}")
    removed = _remove_poster_siblings(realpath)
    LibraryIO().update_entry_fields(realpath, {"image_url": ""})  # coerced to NULL
    return {"ok": True, "realpath": realpath, "removed": removed}


# --------------------------------------------------------------------
# Movie backdrop upload / serve / delete  (16:9 landscape companion
# to the portrait poster). Mirrors the poster pattern with a
# `.backdrop` qualifier in the sibling filename so a movie can have
# both a poster + a backdrop alongside the same video file.
# --------------------------------------------------------------------

def _backdrop_siblings(realpath: str) -> list[str]:
    """Existing sibling backdrop paths (base + '.backdrop' + ext)."""
    import os as _os
    base = _os.path.splitext(realpath)[0]
    return [p for p in (base + ".backdrop" + ext for ext in _LIBRARY_POSTER_EXTS) if _os.path.exists(p)]


def _remove_backdrop_siblings(realpath: str) -> list[str]:
    import os as _os
    removed = []
    for p in _backdrop_siblings(realpath):
        try:
            _os.remove(p)
            removed.append(p)
        except OSError:
            continue
    return removed


@router.post("/entries/upload-backdrop", dependencies=[Depends(require_admin)])
async def upload_backdrop(request: Request):
    """Save a user-uploaded landscape backdrop alongside a movie file.

    Multipart form: field `file` is the image; field `realpath` targets
    the library entry. On success: sibling `{base}.backdrop.{ext}` is
    written, other-extension backdrop siblings are removed, and
    library_entries.movie_backdrop_path is rewritten to a serve URL.

    Same 10 MB cap + .jpg/.jpeg/.png whitelist as poster upload.
    """
    require_master()
    import os as _os

    form = await request.form()
    realpath = (form.get("realpath") or "").strip()
    upload = form.get("file")
    if not realpath:
        raise HTTPException(status_code=400, detail="realpath is required (form field).")
    if upload is None or not hasattr(upload, "filename"):
        raise HTTPException(status_code=400, detail="No file uploaded (expected 'file' form field).")

    row = LibraryIO().get_entry_by_realpath(realpath)
    if row is None:
        raise HTTPException(status_code=404, detail=f"No library entry for realpath {realpath!r}")
    if not _os.path.exists(realpath):
        raise HTTPException(
            status_code=400,
            detail=f"The library entry's file is no longer on disk: {realpath}",
        )

    ext = _os.path.splitext(upload.filename)[1].lower()
    if ext not in _LIBRARY_POSTER_EXTS:
        raise HTTPException(
            status_code=400,
            detail=f"Only {', '.join(_LIBRARY_POSTER_EXTS)} accepted (got {ext!r}).",
        )

    base = _os.path.splitext(realpath)[0]
    image_path = base + ".backdrop" + ext
    tmp = image_path + ".tmp"
    written = 0
    CHUNK = 64 * 1024
    try:
        with open(tmp, "wb") as f:
            while True:
                chunk = await upload.read(CHUNK)
                if not chunk:
                    break
                written += len(chunk)
                if written > _LIBRARY_POSTER_MAX_BYTES:
                    raise HTTPException(
                        status_code=400,
                        detail="Image exceeds 10 MB limit.",
                    )
                f.write(chunk)
    except HTTPException:
        try: _os.remove(tmp)
        except OSError: pass
        raise
    except Exception as e:
        try: _os.remove(tmp)
        except OSError: pass
        raise HTTPException(status_code=500, detail="Backdrop save failed. See server logs for details.")

    _remove_backdrop_siblings(realpath)
    try:
        _os.chmod(tmp, 0o644)
    except OSError:
        pass
    _os.replace(tmp, image_path)

    backdrop_url = f"/library/backdrop?realpath={_url_quote(realpath, safe='')}"
    LibraryIO().update_entry_fields(realpath, {"movie_backdrop_path": backdrop_url})

    return {
        "ok": True,
        "realpath": realpath,
        "image_path": image_path,
        "movie_backdrop_path": backdrop_url,
        "bytes": written,
    }


@router.get("/backdrop")
def get_backdrop(realpath: str):
    """Stream the sibling backdrop for a library entry's video."""
    import os as _os
    from fastapi.responses import FileResponse

    row = LibraryIO().get_entry_by_realpath(realpath)
    if row is None:
        raise HTTPException(status_code=404, detail=f"No library entry for realpath {realpath!r}")

    siblings = _backdrop_siblings(realpath)
    if not siblings:
        raise HTTPException(status_code=404, detail="No local backdrop for this entry.")
    path = siblings[0]
    ext = _os.path.splitext(path)[1].lower()
    media_type = "image/jpeg" if ext in (".jpg", ".jpeg") else "image/png"
    return FileResponse(path, media_type=media_type)


@router.delete("/entries/backdrop", dependencies=[Depends(require_admin)])
def delete_backdrop(realpath: str):
    """Remove every sibling backdrop + null out movie_backdrop_path."""
    require_master()
    row = LibraryIO().get_entry_by_realpath(realpath)
    if row is None:
        raise HTTPException(status_code=404, detail=f"No library entry for realpath {realpath!r}")
    removed = _remove_backdrop_siblings(realpath)
    LibraryIO().update_entry_fields(realpath, {"movie_backdrop_path": ""})  # → NULL
    return {"ok": True, "realpath": realpath, "removed": removed}


# --------------------------------------------------------------------
# Season poster upload / serve (TV episodes — shared across the season)
# --------------------------------------------------------------------
#
# Movie/special posters are sibling files next to the video. Season
# posters are different — by definition, ONE poster per season is
# shared across every episode in that season. So we save it ONCE at
# a deterministic location keyed by (tmdb_show_id, season_number) and
# update season_poster_url on every matching row in a single DB write.
#
# Storage: runtime/season_posters/{show_id}_s{N}.{ext}
# Serve:   GET /library/season-poster?show_id=X&season=N
#
# Decoupling from the on-disk video layout makes this work uniformly
# regardless of whether episodes live in flat folders or nested
# Season-N subdirectories. Files survive scanner orphan pruning
# because they live in runtime/, not under library_roots.

import os as _os_lib  # avoid shadowing other imports
_SEASON_POSTER_DIR = "runtime/season_posters"


def _season_poster_path(show_id: int, season: int) -> Optional[str]:
    """Existing season-poster file path for (show_id, season), or None."""
    base = f"{int(show_id)}_s{int(season)}"
    for ext in _LIBRARY_POSTER_EXTS:
        p = _os_lib.path.join(_SEASON_POSTER_DIR, base + ext)
        if _os_lib.path.exists(p):
            return p
    return None


def _ensure_season_poster_dir() -> None:
    _os_lib.makedirs(_SEASON_POSTER_DIR, exist_ok=True)


def _resolve_show_season(form, body_realpath: Optional[str] = None) -> tuple[int, int]:
    """Pull (tmdb_show_id, season_number) from a form or query body.

    Accepts either explicit show_id+season form fields, OR a realpath
    that resolves to a library row carrying both values. Raises 400
    on missing/invalid input. Centralized so upload + delete share
    the same input contract.
    """
    show_id_raw = (form.get("show_id") if form else None) or body_realpath and None
    season_raw = (form.get("season") if form else None) or None
    realpath = (form.get("realpath") if form else None) or body_realpath

    if show_id_raw and season_raw:
        try:
            return int(show_id_raw), int(season_raw)
        except (TypeError, ValueError):
            raise HTTPException(
                status_code=400,
                detail="show_id and season must be integers.",
            )

    if not realpath:
        raise HTTPException(
            status_code=400,
            detail=("Provide either (show_id + season) form fields OR a "
                    "realpath of an episode whose row carries them."),
        )
    row = LibraryIO().get_entry_by_realpath(realpath)
    if row is None:
        raise HTTPException(status_code=404, detail=f"No library entry for realpath {realpath!r}")
    show_id = row.get("tmdb_show_id")
    season = row.get("season_number")
    if show_id is None or season is None:
        raise HTTPException(
            status_code=400,
            detail=("This row has no tmdb_show_id / season_number set. "
                    "Run TMDB enrichment first, or pass show_id + season explicitly."),
        )
    return int(show_id), int(season)


@router.post("/entries/upload-season-poster", dependencies=[Depends(require_admin)])
async def upload_season_poster(request: Request):
    """Upload a custom season poster, propagated to every episode in
    that season.

    Multipart form: `file` (the image), and EITHER:
      - `show_id` + `season` (explicit), OR
      - `realpath` (resolves show_id/season from the row)

    On success: file saved to runtime/season_posters/, every library
    row matching (show_id, season) gets season_poster_url updated to
    `/library/season-poster?show_id=X&season=N`.

    Same 10 MB cap + jpg/jpeg/png whitelist as the per-row poster
    upload.
    """
    require_master()
    form = await request.form()
    upload = form.get("file")
    if upload is None or not hasattr(upload, "filename"):
        raise HTTPException(status_code=400, detail="No file uploaded (expected 'file' form field).")

    show_id, season = _resolve_show_season(form)

    ext = _os_lib.path.splitext(upload.filename)[1].lower()
    if ext not in _LIBRARY_POSTER_EXTS:
        raise HTTPException(
            status_code=400,
            detail=f"Only {', '.join(_LIBRARY_POSTER_EXTS)} accepted (got {ext!r}).",
        )

    _ensure_season_poster_dir()
    base = f"{show_id}_s{season}"
    image_path = _os_lib.path.join(_SEASON_POSTER_DIR, base + ext)
    tmp = image_path + ".tmp"
    written = 0
    CHUNK = 64 * 1024
    try:
        with open(tmp, "wb") as f:
            while True:
                chunk = await upload.read(CHUNK)
                if not chunk:
                    break
                written += len(chunk)
                if written > _LIBRARY_POSTER_MAX_BYTES:
                    raise HTTPException(status_code=400, detail="Image exceeds 10 MB limit.")
                f.write(chunk)
    except HTTPException:
        try: _os_lib.remove(tmp)
        except OSError: pass
        raise
    except Exception as e:
        try: _os_lib.remove(tmp)
        except OSError: pass
        raise HTTPException(status_code=500, detail="Save failed. See server logs for details.")

    # Remove other-extension siblings so which-one-wins is unambiguous
    for o_ext in _LIBRARY_POSTER_EXTS:
        if o_ext == ext:
            continue
        other = _os_lib.path.join(_SEASON_POSTER_DIR, base + o_ext)
        try: _os_lib.remove(other)
        except OSError: pass

    try:
        _os_lib.chmod(tmp, 0o644)
    except OSError:
        pass
    _os_lib.replace(tmp, image_path)

    # Single DB write updates every episode in (show, season) at once.
    poster_url = f"/library/season-poster?show_id={show_id}&season={season}"
    affected = LibraryIO().update_season_poster_for_show_season(
        tmdb_show_id=show_id, season_number=season, poster_url=poster_url,
    )
    return {
        "ok": True,
        "show_id": show_id,
        "season": season,
        "image_path": image_path,
        "poster_url": poster_url,
        "rows_updated": affected,
        "bytes": written,
    }


@router.get("/season-poster")
def get_season_poster(show_id: int, season: int):
    """Stream the uploaded season poster for (show_id, season). 404 if
    no upload exists — the TMDB CDN URL stored in season_poster_url
    is what the UI/clients use in that case (this endpoint is only
    hit when an override has been uploaded)."""
    from fastapi.responses import FileResponse
    path = _season_poster_path(show_id, season)
    if not path:
        raise HTTPException(status_code=404, detail="No uploaded season poster for this (show_id, season).")
    ext = _os_lib.path.splitext(path)[1].lower()
    media_type = "image/jpeg" if ext in (".jpg", ".jpeg") else "image/png"
    return FileResponse(path, media_type=media_type)


@router.delete("/entries/season-poster", dependencies=[Depends(require_admin)])
def delete_season_poster(show_id: Optional[int] = None,
                          season: Optional[int] = None,
                          realpath: Optional[str] = None):
    """Remove the uploaded season-poster file + clear season_poster_url
    on every episode in that (show, season). Like the per-row poster
    DELETE: the next enrich cycle's backfill can repopulate from the
    TMDB CDN URL.

    Accepts either explicit show_id+season query params, or a realpath
    we resolve to those values.
    """
    require_master()
    # Build a tiny mock-form so _resolve_show_season can do its job
    class _F:
        def __init__(self, **kw): self._d = kw
        def get(self, k): return self._d.get(k)
    form = _F(show_id=show_id, season=season, realpath=realpath)
    sid, sn = _resolve_show_season(form)

    removed = []
    for ext in _LIBRARY_POSTER_EXTS:
        p = _os_lib.path.join(_SEASON_POSTER_DIR, f"{sid}_s{sn}{ext}")
        if _os_lib.path.exists(p):
            try:
                _os_lib.remove(p)
                removed.append(p)
            except OSError:
                continue
    affected = LibraryIO().update_season_poster_for_show_season(
        tmdb_show_id=sid, season_number=sn, poster_url=None,
    )
    return {
        "ok": True,
        "show_id": sid,
        "season": sn,
        "removed": removed,
        "rows_updated": affected,
    }


# --------------------------------------------------------------------
# Episode still upload / serve (per-episode override)
# --------------------------------------------------------------------
#
# Per-episode parallel of the season-poster upload. Episode stills
# are unique per episode (unlike season posters which are shared),
# so storage is keyed by realpath. We hash the realpath to keep the
# filename safe regardless of unicode/special chars.
#
# Storage: runtime/episode_stills/<sha1(realpath)>.{ext}
# Serve:   GET /library/episode-still?realpath=<realpath>
#
# now_showing.py was updated to skip TMDB_STILL_BASE prefixing when
# episode_still_path is already a fully-qualified URL — so writing
# "/library/episode-still?..." into the column works for every
# downstream consumer (Mac player, Linux Tk, web Guide, NowShowing
# card all read pre-resolved episode_still_url, not the raw column).

import hashlib as _hashlib
_EPISODE_STILL_DIR = "runtime/episode_stills"


def _episode_still_filename(realpath: str, ext: str) -> str:
    """sha1(realpath) is stable across reset+rebuild as long as the
    realpath itself doesn't move on disk. Uses 16 chars of the hash
    — collision-prob negligible at fleet size, filename stays short."""
    digest = _hashlib.sha1(realpath.encode("utf-8")).hexdigest()[:16]
    return f"{digest}{ext}"


def _episode_still_path(realpath: str) -> Optional[str]:
    for ext in _LIBRARY_POSTER_EXTS:
        p = _os_lib.path.join(_EPISODE_STILL_DIR, _episode_still_filename(realpath, ext))
        if _os_lib.path.exists(p):
            return p
    return None


def _ensure_episode_still_dir() -> None:
    _os_lib.makedirs(_EPISODE_STILL_DIR, exist_ok=True)


def _store_generated_still(realpath: str,
                           duration: Optional[float]) -> Optional[str]:
    """Grab a representative frame from `realpath` into the episode-
    still dir (same storage uploads use) and point episode_still_path
    at it. Returns the /library/episode-still URL on success, else
    None. Caller is responsible for the "don't overwrite an existing
    still" policy."""
    from krevon.episode_still_gen import grab_frame
    _ensure_episode_still_dir()
    dest = _os_lib.path.join(_EPISODE_STILL_DIR,
                             _episode_still_filename(realpath, ".jpg"))
    if not grab_frame(realpath, duration, dest):
        return None
    # Generated still is always .jpg — drop any stale other-ext
    # sibling so the which-one-wins lookup is unambiguous.
    for o_ext in _LIBRARY_POSTER_EXTS:
        if o_ext == ".jpg":
            continue
        other = _os_lib.path.join(_EPISODE_STILL_DIR,
                                  _episode_still_filename(realpath, o_ext))
        try:
            _os_lib.remove(other)
        except OSError:
            pass
    still_url = f"/library/episode-still?realpath={_url_quote(realpath, safe='')}"
    LibraryIO().update_entry_fields(realpath,
                                    {"episode_still_path": still_url})
    return still_url


@router.post("/entries/generate-episode-still", dependencies=[Depends(require_admin)])
async def generate_episode_still(request: Request):
    """Generate ONE episode's still from its video (ffmpeg frame
    grab). Body: {realpath}. Overwrites whatever is there for this
    episode — it's an explicit single-episode operator action
    (the bulk pass below is the one that skips existing stills)."""
    require_master()
    body = await request.json()
    realpath = (body.get("realpath") or "").strip()
    if not realpath:
        raise HTTPException(status_code=400, detail="realpath is required.")
    row = LibraryIO().get_entry_by_realpath(realpath)
    if row is None:
        raise HTTPException(status_code=404,
                            detail=f"No library entry for realpath {realpath!r}")
    url = _store_generated_still(realpath, row.get("duration"))
    if not url:
        raise HTTPException(
            status_code=502,
            detail="Frame grab failed (see server log). Source unreadable, "
                   "too short, or ffmpeg error.")
    return {"ok": True, "realpath": realpath, "episode_still_path": url}


@router.post("/tv-shows/{derived_tag}/generate-stills", dependencies=[Depends(require_admin)])
def generate_show_stills(derived_tag: str):
    """Background pass: generate a still from video for every episode
    in the show that has NO still yet (never overwrites a TMDB /
    TVmaze / uploaded one). One ffmpeg at a time in a daemon thread;
    poll /library/tv-shows/generate-stills/status."""
    require_master()
    detail = LibraryIO().get_tv_show_detail(derived_tag)
    if detail is None:
        raise HTTPException(status_code=404,
                            detail=f"No TV show with tag '{derived_tag}'")
    targets = []
    for season in detail.get("seasons", []):
        for ep in season.get("episodes", []):
            if (ep.get("episode_still_path") or "").strip():
                continue
            rp = ep.get("realpath")
            if rp:
                targets.append((rp, ep.get("duration")))

    from krevon.episode_still_gen import progress as _prog
    if not _prog.start(derived_tag, len(targets)):
        raise HTTPException(status_code=409,
                            detail="A still-generation pass is already running.")

    def _run():
        try:
            for rp, dur in targets:
                base = rp.rsplit("/", 1)[-1]
                try:
                    url = _store_generated_still(rp, dur)
                    _prog.tick(current=base, filled=bool(url),
                               failed=not url)
                except Exception as ex:  # noqa: BLE001
                    _log.warning("generate-stills: %s failed: %s", rp, ex)
                    _prog.tick(current=base, failed=True)
            _prog.finish()
        except Exception as ex:  # noqa: BLE001
            _prog.finish(error=str(ex))

    import threading as _th
    _th.Thread(target=_run, daemon=True).start()
    return {"ok": True, "started": True, "total": len(targets)}


@router.get("/tv-shows/generate-stills/status")
def generate_show_stills_status():
    """Poll endpoint for the per-show video-still generation pass."""
    from krevon.episode_still_gen import progress as _prog
    return _prog.snapshot()


# ----------------------------------------------------------------------
# Subtitle fetch (OpenSubtitles). Sidecar named from the VIDEO file
# (<base>.<lang>.srt) so the existing player sidecar path serves it
# with no player change. Matching is by moviehash + (for episodes)
# the show's tmdb id + S/E — never the messy filename. Gate: skip a
# file that already has ANY subtitle (sidecar or embedded).
# ----------------------------------------------------------------------

def _sf_app_key() -> bool:
    from krevon.subtitle_fetch import APP_API_KEY
    return bool(APP_API_KEY)


def _subtitle_ctx():
    """(client, cfg) from the saved Subtitles settings, or raise a
    clear 400. Creds required; the per-show bulk also needs enabled."""
    from krevon.server.api.features import load_subtitles_config
    from krevon.subtitle_fetch import OpenSubtitlesClient
    cfg = load_subtitles_config()
    if not (cfg["opensubtitles_api_key"]
            and cfg["opensubtitles_username"]
            and cfg["opensubtitles_password"]):
        raise HTTPException(
            status_code=400,
            detail="OpenSubtitles isn't configured. Add "
                   + ("your OpenSubtitles username and password"
                      if _sf_app_key() else "an Api-Key, username and password")
                   + " on the API Keys page. A free OpenSubtitles account "
                   "works; a paid one just raises the daily download limit.")
    client = OpenSubtitlesClient(cfg["opensubtitles_api_key"],
                                 cfg["opensubtitles_username"],
                                 cfg["opensubtitles_password"])
    return client, cfg


def _subtitle_search_keys(row: Dict[str, Any]):
    """(is_movie, tmdb_id, parent_tmdb_id, season, episode) for a
    library row. Movies have no tmdb column → rely on moviehash;
    episodes use the show's tmdb_show_id + S/E."""
    is_movie = (row.get("category") == "movies")
    if is_movie:
        return True, None, None, None, None
    return (False, None, row.get("tmdb_show_id"),
            row.get("season_number"), row.get("episode_number"))


_SUB_QUERY_STOP = (
    "1080p", "720p", "2160p", "4k", "480p", "bluray", "blu-ray",
    "brrip", "bdrip", "webrip", "web-dl", "webdl", "web", "hdrip",
    "dvdrip", "hdtv", "x264", "x265", "h264", "h265", "hevc", "avc",
    "aac", "ac3", "dts", "ddp5", "dd5", "5.1", "7.1", "hc", "hq",
    "remux", "proper", "repack", "extended", "uncut", "imax",
)


def _subtitle_query(row: Dict[str, Any]):
    """(query_title, year) title fallback for the subtitle search.
    Movies have no tmdb id, so when the file hash isn't on
    OpenSubtitles a title+year query is the only way to match (the
    Dracula-2025 case). Movie title comes from the FILENAME (the
    library `title` is often the short TMDB name, e.g. just
    'Dracula') truncated at the year / first release tag; episodes
    fall back to the show title + their season/episode."""
    if row.get("category") != "movies":
        return ((row.get("show_title") or "").strip() or None, None)
    import os as _os
    import re as _re
    stem = _os.path.splitext(_os.path.basename(
        row.get("realpath") or ""))[0]
    words = _re.split(r"[.\s_]+", stem)
    out, yr = [], None
    for w in words:
        lw = w.lower().strip("()[]-")
        if _re.fullmatch(r"(19|20)\d{2}", lw):
            yr = int(lw)
            break
        if lw in _SUB_QUERY_STOP:
            break
        # Drop scene season/episode/movie tags (S07M01, S01E02, S07,
        # E14) — these aren't part of the title and zero out the
        # OpenSubtitles text search (the MacGyver TV-movie case).
        if _re.fullmatch(r"s\d{1,3}(e|m|x)?\d{0,3}", lw) or \
           _re.fullmatch(r"(e|ep|m)\d{1,3}", lw):
            continue
        if w.strip("()[]-"):
            out.append(w.strip("()[]-"))
    query = " ".join(out).strip() or (row.get("title") or "").strip()
    if yr is None:
        try:
            yr = int(str(row.get("release_year") or "").strip()[:4])
        except (TypeError, ValueError):
            yr = None
    return (query or None, yr)


@router.post("/entries/fetch-subtitles", dependencies=[Depends(require_admin)])
async def fetch_subtitles_one(request: Request):
    """Fetch subtitles for a single file (movie or episode). Body:
    {realpath, force?}. Explicit operator action — by default still
    skips a file that already has subs; `force:true` fetches anyway
    (still never overwrites an existing same-name sidecar)."""
    require_master()
    body = await request.json()
    realpath = (body.get("realpath") or "").strip()
    force = bool(body.get("force"))
    if not realpath:
        raise HTTPException(status_code=400, detail="realpath is required.")
    row = LibraryIO().get_entry_by_realpath(realpath)
    if row is None:
        raise HTTPException(status_code=404,
                            detail=f"No library entry for realpath {realpath!r}")
    import krevon.subtitle_fetch as _sf
    if not force and _sf.has_any_subtitle(realpath):
        return {"ok": True, "realpath": realpath, "skipped": True,
                "reason": "already has subtitles (sidecar or embedded)"}
    client, cfg = _subtitle_ctx()
    is_movie, tmdb_id, parent, sn, en = _subtitle_search_keys(row)
    q, yr = _subtitle_query(row)
    try:
        res = _sf.fetch_for(realpath, languages=cfg["languages"],
                            tmdb_id=tmdb_id, parent_tmdb_id=parent,
                            season=sn, episode=en, is_movie=is_movie,
                            client=client, query=q, year=yr)
    except _sf.OpenSubtitlesError as e:
        raise HTTPException(status_code=502, detail=str(e))
    return {"ok": True, **res}


@router.post("/tv-shows/{derived_tag}/fetch-subtitles", dependencies=[Depends(require_admin)])
def fetch_subtitles_show(derived_tag: str):
    """Background pass: fetch subtitles for every episode in the show
    that has NO subtitle yet (sidecar or embedded). One at a time in
    a daemon thread; poll /library/subtitles/fetch-status. Stops
    early if the OpenSubtitles quota/rate limit is hit."""
    require_master()
    detail = LibraryIO().get_tv_show_detail(derived_tag)
    if detail is None:
        raise HTTPException(status_code=404,
                            detail=f"No TV show with tag '{derived_tag}'")
    client, cfg = _subtitle_ctx()
    if not cfg["enabled"]:
        raise HTTPException(
            status_code=400,
            detail="Subtitle fetching is turned off. Enable it on the "
                   "Features page first.")
    eps = []
    for season in detail.get("seasons", []):
        for ep in season.get("episodes", []):
            rp = ep.get("realpath")
            if rp:
                eps.append({"realpath": rp,
                            "tmdb_show_id": ep.get("tmdb_show_id"),
                            "season_number": ep.get("season_number"),
                            "episode_number": ep.get("episode_number"),
                            "show_title": ep.get("show_title")
                            or detail.get("show_title"),
                            "category": "shows"})

    import krevon.subtitle_fetch as _sf
    if not _sf.progress.start(derived_tag, len(eps)):
        raise HTTPException(status_code=409,
                            detail="A subtitle fetch pass is already running.")

    langs = cfg["languages"]

    def _run():
        try:
            for ep in eps:
                rp = ep["realpath"]
                base = rp.rsplit("/", 1)[-1]
                try:
                    if _sf.has_any_subtitle(rp):
                        _sf.progress.tick(current=base, skipped=True)
                        continue
                    _, _, parent, sn, en = _subtitle_search_keys(ep)
                    q, yr = _subtitle_query(ep)
                    res = _sf.fetch_for(
                        rp, languages=langs, tmdb_id=None,
                        parent_tmdb_id=parent, season=sn, episode=en,
                        is_movie=False, client=client, query=q, year=yr)
                    got = sum(1 for v in (res.get("results") or {}).values()
                              if v == "fetched")
                    _sf.progress.tick(current=base, fetched=got,
                                      failed=(got == 0))
                    if res.get("fatal"):
                        _sf.progress.finish(error=res["fatal"])
                        return
                except Exception as ex:  # noqa: BLE001
                    _log.warning("fetch-subtitles: %s failed: %s", rp, ex)
                    _sf.progress.tick(current=base, failed=True)
            _sf.progress.finish()
        except Exception as ex:  # noqa: BLE001
            _sf.progress.finish(error=str(ex))

    import threading as _th
    _th.Thread(target=_run, daemon=True).start()
    return {"ok": True, "started": True, "total": len(eps)}


@router.get("/subtitles/fetch-status")
def fetch_subtitles_status():
    """Poll endpoint for the per-show subtitle fetch pass."""
    import krevon.subtitle_fetch as _sf
    return _sf.progress.snapshot()


@router.get("/entries/subtitle-status")
def subtitle_status_one(realpath: str):
    """Current subtitle truth for one file (modal): sidecar
    filenames + whether an embedded subtitle stream exists (one
    ffprobe — fine for a single file)."""
    import krevon.subtitle_fetch as _sf
    return {"ok": True, "realpath": realpath,
            **_sf.subtitle_status(realpath)}


@router.post("/entries/upload-episode-still", dependencies=[Depends(require_admin)])
async def upload_episode_still(request: Request):
    """Upload a custom episode still for a single library row.

    Multipart form: `file` (image), `realpath` (target row).
    Saves to runtime/episode_stills/<sha1(realpath)>.{ext}, removes
    other-extension files for the same realpath, sets episode_still_path
    to a /library/episode-still?realpath=... URL. Same 10 MB cap +
    jpg/jpeg/png whitelist as the other upload endpoints.
    """
    require_master()
    form = await request.form()
    realpath = (form.get("realpath") or "").strip()
    upload = form.get("file")
    if not realpath:
        raise HTTPException(status_code=400, detail="realpath is required (form field).")
    if upload is None or not hasattr(upload, "filename"):
        raise HTTPException(status_code=400, detail="No file uploaded (expected 'file' form field).")

    row = LibraryIO().get_entry_by_realpath(realpath)
    if row is None:
        raise HTTPException(status_code=404, detail=f"No library entry for realpath {realpath!r}")

    ext = _os_lib.path.splitext(upload.filename)[1].lower()
    if ext not in _LIBRARY_POSTER_EXTS:
        raise HTTPException(
            status_code=400,
            detail=f"Only {', '.join(_LIBRARY_POSTER_EXTS)} accepted (got {ext!r}).",
        )

    _ensure_episode_still_dir()
    image_path = _os_lib.path.join(_EPISODE_STILL_DIR, _episode_still_filename(realpath, ext))
    tmp = image_path + ".tmp"
    written = 0
    CHUNK = 64 * 1024
    try:
        with open(tmp, "wb") as f:
            while True:
                chunk = await upload.read(CHUNK)
                if not chunk:
                    break
                written += len(chunk)
                if written > _LIBRARY_POSTER_MAX_BYTES:
                    raise HTTPException(status_code=400, detail="Image exceeds 10 MB limit.")
                f.write(chunk)
    except HTTPException:
        try: _os_lib.remove(tmp)
        except OSError: pass
        raise
    except Exception as e:
        try: _os_lib.remove(tmp)
        except OSError: pass
        raise HTTPException(status_code=500, detail="Save failed. See server logs for details.")

    # Remove other-extension siblings for this realpath
    for o_ext in _LIBRARY_POSTER_EXTS:
        if o_ext == ext:
            continue
        other = _os_lib.path.join(_EPISODE_STILL_DIR, _episode_still_filename(realpath, o_ext))
        try: _os_lib.remove(other)
        except OSError: pass

    try:
        _os_lib.chmod(tmp, 0o644)
    except OSError:
        pass
    _os_lib.replace(tmp, image_path)

    still_url = f"/library/episode-still?realpath={_url_quote(realpath, safe='')}"
    LibraryIO().update_entry_fields(realpath, {"episode_still_path": still_url})

    return {
        "ok": True,
        "realpath": realpath,
        "image_path": image_path,
        "episode_still_path": still_url,
        "bytes": written,
    }


@router.get("/episode-still")
async def get_episode_still(realpath: str, request: Request):
    """Stream the locally-stored episode still for `realpath`. Sources
    are unified — any of these write to runtime/episode_stills/:
      - operator upload
      - ffmpeg frame grab
      - TMDB image cache agent (Phase D.1)
    404 if no local file exists.

    On a PLAYER box there is no local still store (frame grabs + the
    D.1 cache live on the master), so proxy the read to the master —
    otherwise the on-TV TV Shows hub's Continue-Watching stills 404 and
    vanish. Inert on the master (is_player() False → local serving)."""
    from krevon.server.api._master_proxy import proxy_get_to_master_if_player
    proxied = await proxy_get_to_master_if_player(request)
    if proxied is not None:
        return proxied
    from fastapi.responses import FileResponse
    path = _episode_still_path(realpath)
    if not path:
        # The file may have just moved (renamed, converted) and its still
        # not yet with it: move what's waiting, then look again.
        try:
            import asyncio as _asyncio_still
            from krevon.library_io import apply_episode_still_moves
            from krevon.station_manager import StationManager
            if await _asyncio_still.to_thread(apply_episode_still_moves,
                                       StationManager().server_conf["db_path"]):
                path = _episode_still_path(realpath)
        except Exception as e:  # noqa: BLE001
            _log.debug("pending still moves not applied: %s", e)
    if not path:
        raise HTTPException(status_code=404, detail="No locally stored episode still for this realpath.")
    ext = _os_lib.path.splitext(path)[1].lower()
    media_type = "image/jpeg" if ext in (".jpg", ".jpeg") else "image/png"
    return FileResponse(path, media_type=media_type)


@router.get("/show-poster")
async def get_show_poster(tmdb_show_id: int, request: Request):
    """Stream a locally-cached TMDB show poster by tmdb_show_id. Used
    after the tmdb_image_cache_agent has downloaded the poster and
    rewritten show_poster_url to point at this endpoint, so post-
    cache the household never has to leave the LAN to render the
    show grid.

    On a PLAYER box the poster cache lives on the master, so proxy the
    read there (players otherwise fall back to the TMDB CDN, which fails
    when the webview can't reach the internet). Inert on the master."""
    from krevon.server.api._master_proxy import proxy_get_to_master_if_player
    proxied = await proxy_get_to_master_if_player(request)
    if proxied is not None:
        return proxied
    from fastapi.responses import FileResponse
    from krevon.tmdb_image_cache import local_show_poster_path
    path = local_show_poster_path(tmdb_show_id)
    if not path:
        raise HTTPException(status_code=404, detail="No cached poster for this show.")
    ext = _os_lib.path.splitext(path)[1].lower()
    media_type = "image/jpeg" if ext in (".jpg", ".jpeg") else "image/png"
    return FileResponse(path, media_type=media_type)


@router.get("/tmdb-image/{key}")
async def get_tmdb_image(key: str, request: Request):
    """The master's copy of a movie poster or backdrop from TMDB, by the
    key tmdb_image_cache.local_url_for() hands out (2026-12-06): the PPV
    catalog and now-showing give TVs this address once the copy exists,
    so movie artwork comes over the LAN and works without internet.
    On a player, read from the master."""
    from krevon.server.api._master_proxy import proxy_get_to_master_if_player
    proxied = await proxy_get_to_master_if_player(request)
    if proxied is not None:
        return proxied
    from fastapi.responses import FileResponse
    from krevon.tmdb_image_cache import local_tmdb_image_path
    path = local_tmdb_image_path(key)
    if not path:
        raise HTTPException(status_code=404, detail="No copy of this image.")
    ext = _os_lib.path.splitext(path)[1].lower()
    media_type = {".png": "image/png", ".webp": "image/webp"}.get(ext, "image/jpeg")
    return FileResponse(path, media_type=media_type, headers={"Cache-Control": "public, max-age=86400"})


@router.delete("/entries/episode-still", dependencies=[Depends(require_admin)])
def delete_episode_still(realpath: str):
    """Remove the uploaded episode still + clear episode_still_path so
    the next enrich pass can repopulate from TMDB."""
    require_master()
    row = LibraryIO().get_entry_by_realpath(realpath)
    if row is None:
        raise HTTPException(status_code=404, detail=f"No library entry for realpath {realpath!r}")
    removed = []
    for ext in _LIBRARY_POSTER_EXTS:
        p = _os_lib.path.join(_EPISODE_STILL_DIR, _episode_still_filename(realpath, ext))
        if _os_lib.path.exists(p):
            try:
                _os_lib.remove(p)
                removed.append(p)
            except OSError:
                continue
    LibraryIO().update_entry_fields(realpath, {"episode_still_path": ""})
    return {"ok": True, "realpath": realpath, "removed": removed}


# --------------------------------------------------------------------
# Reconciliation: rename detection + manual resolution UI back-end
# --------------------------------------------------------------------
#
# After a scan, the reconciliation pass in library_io pairs orphaned
# rows (file disappeared from disk) with newly-inserted rows by
# (file_size, mtime). Unique matches relink in place. Anything
# ambiguous lands in `library_pending_reconcile` for the operator to
# resolve via the /admin/library_reconcile.html page.
#
# Three endpoints back the UI:
#   GET  /library/reconcile/pending  → list ambiguous pairs
#   POST /library/reconcile/resolve  → link a chosen pair OR skip it
#   POST /library/plans/rebuild      → manual plan rewrite for ad-hoc use


@router.get("/settings")
def library_settings_get():
    """Return library-scanner settings: currently the partial_hash toggle.
    Lives under main_config['library']. Defaults to off when missing."""
    require_master()
    from krevon.station_io import StationIO
    cfg = StationIO().load_main_config() or {}
    lib = cfg.get("library", {}) if isinstance(cfg, dict) else {}
    return {
        "partial_hash_enabled": bool(lib.get("partial_hash_enabled", False)),
    }


@router.put("/settings", dependencies=[Depends(require_admin)])
async def library_settings_put(request: Request):
    """Update library-scanner settings.
    Body: {"partial_hash_enabled": <bool>}
    Writes the change into main_config.json atomically. Takes effect
    on the next scan; existing rows lazily fill their partial_hash
    column as the scanner re-touches them.
    """
    require_master()
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Body must be JSON object.")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Body must be JSON object.")

    from krevon.station_io import StationIO
    sio = StationIO()

    # All read-modify-write happens inside the helper's lock — the
    # caller's `changed` list captures whether anything actually
    # moved so we can skip the StationManager reload on no-op
    # requests. (Code review 2026-05-13 P1 #27.)
    changed: list = []
    lib: dict = {}

    def _apply(cfg: dict) -> None:
        nonlocal lib
        lib = dict(cfg.get("library") or {})
        if "partial_hash_enabled" in body:
            v = bool(body["partial_hash_enabled"])
            if lib.get("partial_hash_enabled") != v:
                lib["partial_hash_enabled"] = v
                changed.append("partial_hash_enabled")
        cfg["library"] = lib

    try:
        sio.update_main_config(_apply)
    except OSError as e:
        raise HTTPException(status_code=500,
                            detail=f"failed to write main_config.json: {e}")

    if changed:
        # Refresh StationManager so the next scan picks up the new
        # value without a server restart.
        try:
            from krevon.station_manager import StationManager
            StationManager()._reload_stations()
        except Exception:
            pass
    return {
        "ok": True,
        "library": lib,
        "changed": changed,
    }


@router.get("/reconcile/pending")
def reconcile_pending():
    """Return every unresolved entry in `library_pending_reconcile`
    with the old row's metadata + the list of candidate new realpaths.
    The UI renders one row per pending entry with a dropdown of
    candidates and a "skip" action.
    """
    require_master()
    from krevon.db_util import connect_db
    import json as _json
    db_path = LibraryIO().db_path
    items = []
    with connect_db(db_path) as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT pr.id, pr.old_dbid, pr.old_realpath, "
            "       pr.candidate_new_realpaths, pr.detected_at, "
            "       le.title, le.show_title, le.episode_title, le.derived_tag "
            "FROM library_pending_reconcile pr "
            "LEFT JOIN library_entries le ON le.id = pr.old_dbid "
            "WHERE pr.resolution IS NULL "
            "ORDER BY pr.detected_at DESC, pr.id DESC"
        )
        for row in cur.fetchall():
            try:
                cands = _json.loads(row[3]) if row[3] else []
            except Exception:
                cands = []
            items.append({
                "pending_id":      row[0],
                "old_dbid":        row[1],
                "old_realpath":    row[2],
                "candidates":      cands,
                "detected_at":     row[4],
                "title":           row[5],
                "show_title":      row[6],
                "episode_title":   row[7],
                "derived_tag":     row[8],
            })
    return {"pending": items, "count": len(items)}


@router.post("/reconcile/resolve", dependencies=[Depends(require_admin)])
async def reconcile_resolve(request: Request):
    """Resolve one pending reconcile entry.

    Body:
      {
        "pending_id":   <int>,                  required
        "action":       "link" | "skip",        required
        "chosen_new_realpath": <str>            required if action="link"
                                                must be one of the candidates
      }

    On "link":
      - UPDATE the OLD row's realpath/path to the chosen new realpath
      - DELETE the NEW duplicate row (at the chosen realpath)
      - Mark pending entry resolved
      - Trigger plan rewrite for any liquid_blocks that referenced
        the old realpath (so the schedule survives the rename)

    On "skip":
      - Just mark pending entry resolved=skipped
      - The orphan row is now eligible for `delete_orphans` next scan
        (and the new row at one of the candidate paths stays as its
        own fresh dbid — caller is saying "these aren't the same file")
    """
    require_master()
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Body must be JSON object.")
    pending_id = body.get("pending_id")
    action = body.get("action")
    chosen = body.get("chosen_new_realpath")
    if not isinstance(pending_id, int):
        raise HTTPException(status_code=400, detail="pending_id (int) required.")
    if action not in ("link", "skip"):
        raise HTTPException(status_code=400, detail="action must be 'link' or 'skip'.")
    if action == "link" and not chosen:
        raise HTTPException(status_code=400, detail="chosen_new_realpath required for action=link.")

    from krevon.db_util import connect_db
    import json as _json
    db_path = LibraryIO().db_path
    with connect_db(db_path) as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT old_dbid, old_realpath, candidate_new_realpaths "
            "FROM library_pending_reconcile WHERE id = ? AND resolution IS NULL",
            (pending_id,),
        )
        row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail=f"No unresolved pending entry id={pending_id}.")
        old_dbid, old_realpath, cand_json = row
        try:
            cand_list = _json.loads(cand_json) if cand_json else []
        except Exception:
            cand_list = []

        relinked: list = []
        if action == "link":
            if chosen not in cand_list:
                raise HTTPException(
                    status_code=400,
                    detail=f"chosen_new_realpath {chosen!r} is not one of the recorded candidates.",
                )
            # Look up the new row for the chosen realpath so we can
            # carry its current `path` (display path) AND its
            # location-derived columns (derived_tag / bump_theme /
            # system / folder_id) through to the old row, then delete
            # the duplicate.
            cur.execute(
                "SELECT id, path, derived_tag, bump_theme, system, folder_id "
                "FROM library_entries WHERE realpath = ?",
                (chosen,),
            )
            new_row = cur.fetchone()
            if not new_row:
                raise HTTPException(
                    status_code=409,
                    detail=f"Candidate {chosen!r} no longer exists in library_entries (scanned away?).",
                )
            new_dbid = new_row[0]
            cur.execute(
                "SELECT derived_tag FROM library_entries WHERE id = ?",
                (old_dbid,),
            )
            old_tag_row = cur.fetchone()
            # DELETE the new row first so its realpath is free, then
            # UPDATE the old row. Same UNIQUE(realpath) trap as the
            # auto-relink path in reconcile_renames. Use the shared
            # helper so the reset logic stays in one place.
            cur.execute("DELETE FROM library_entries WHERE id = ?", (new_dbid,))
            from krevon.library_io import _relink_update_with_enrichment_reset
            _relink_update_with_enrichment_reset(
                cur,
                {"id": old_dbid, "realpath": old_realpath,
                 "derived_tag": old_tag_row[0] if old_tag_row else None},
                {"realpath": chosen, "path": new_row[1],
                 "derived_tag": new_row[2], "bump_theme": new_row[3],
                 "system": new_row[4], "folder_id": new_row[5]},
            )
            relinked.append({
                "dbid":          old_dbid,
                "old_realpath":  old_realpath,
                "new_realpath":  chosen,
            })

        cur.execute(
            "UPDATE library_pending_reconcile "
            "SET resolution = ?, chosen_new_realpath = ?, "
            "    resolved_at = CURRENT_TIMESTAMP "
            "WHERE id = ?",
            ("linked" if action == "link" else "skipped",
             chosen if action == "link" else None,
             pending_id),
        )
        conn.commit()

    # Plan rewrite outside the lib DB transaction (writes to the
    # liquid blocks DB through LiquidIO + its own connection).
    plan_rewrite_summary = {"blocks_examined": 0, "blocks_rewritten": 0,
                            "paths_replaced": 0, "errors": []}
    if relinked:
        try:
            from krevon.library_post_scan import rebuild_plans_for_relinked_paths
            plan_rewrite_summary = rebuild_plans_for_relinked_paths(relinked)
        except Exception as e:
            plan_rewrite_summary["errors"].append(str(e))

    return {
        "ok":            True,
        "pending_id":    pending_id,
        "action":        action,
        "relinked":      relinked,
        "plan_rewrite":  plan_rewrite_summary,
    }


@router.post("/plans/rebuild", dependencies=[Depends(require_admin)])
async def plans_rebuild_manual(request: Request):
    """Manually trigger a plan_json refresh against the current
    library state. Power-user escape hatch — the relink-driven
    auto-rewrite covers the normal case, but this endpoint exists
    for "I edited some realpaths by hand, refresh everything."

    Body (all optional):
      {
        "old_to_new": {"<old_realpath>": "<new_realpath>", ...}
      }

    If `old_to_new` is empty or omitted, this is a no-op (we don't
    have a generalized "scan every block and verify each path"
    primitive yet — that would be a different operation).
    """
    require_master()
    try:
        body = await request.json()
    except Exception:
        body = {}
    old_to_new = body.get("old_to_new") or {}
    if not isinstance(old_to_new, dict) or not old_to_new:
        return {"ok": True, "plan_rewrite": {"blocks_examined": 0,
                                             "blocks_rewritten": 0,
                                             "paths_replaced": 0, "errors": []}}
    relinked = [
        {"old_realpath": k, "new_realpath": v}
        for k, v in old_to_new.items()
        if isinstance(k, str) and isinstance(v, str)
    ]
    from krevon.library_post_scan import rebuild_plans_for_relinked_paths
    summary = rebuild_plans_for_relinked_paths(relinked)
    return {"ok": True, "plan_rewrite": summary}


# --------------------------------------------------------------------
# Phase 1 of KREVON_GLOBAL_TAGS rollout — READ-ONLY diagnostics.
#
# These endpoints surface the library_folders + library_shows tables
# for operator visibility. Pure read-only, zero scheduler / generator
# interaction. Originally lived behind /static/phase1_diagnostics.html
# during the global-tags-rollout soak; that page was deleted
# 2026-05-13 since the Tags page now covers the same surface for
# operators. Endpoints kept because internal tooling and the Tags
# page itself consume them.
# --------------------------------------------------------------------


@router.get("/entries/by-folder/{folder_id}")
def entries_by_folder(folder_id: str, request: Request):
    """Phase 2 picker support: list every library_entries row whose
    folder_id matches. Sorted so TV episodes come back in
    season/episode order, movies + flat-category by title.

    Returns a small projection (id/uuid/title/realpath/show_title/
    season/episode/category) — enough for the browse-picker UI to
    render rows with checkboxes; the full row is fetchable elsewhere
    if the consumer ever needs it. Cheap; no joins.

    Adult-content gating (§13.7): if the folder's dominant entry
    category is 'adult' and the caller lacks adult access, return
    404 (no existence leak — same shape as a missing folder). For
    mixed folders, individual adult entries are stripped from the
    result."""
    import sqlite3
    from krevon.db_util import connect_db
    from krevon.library_io import LibraryIO
    io = LibraryIO()
    has_access = caller_has_adult_access(request)
    rows = []
    with connect_db(io.db_path) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        if not has_access:
            # Probe the dominant category. If everything in this
            # folder (or its members at least) is adult, we 404.
            cur.execute(
                "SELECT category, COUNT(*) AS n FROM library_entries "
                " WHERE folder_id = ? AND category IS NOT NULL "
                " GROUP BY category ORDER BY n DESC LIMIT 1",
                (folder_id,),
            )
            dom = cur.fetchone()
            if dom is not None and dom["category"] == _ADULT_CATEGORY:
                cur.close()
                raise HTTPException(status_code=404,
                                    detail="folder not found")
        cur.execute(
            "SELECT id, uuid, title, realpath, show_title, "
            "       season_number, episode_number, episode_title, "
            "       category, derived_tag, duration "
            "  FROM library_entries "
            " WHERE folder_id = ? "
            " ORDER BY "
            "   COALESCE(season_number, 9999), "
            "   COALESCE(episode_number, 9999), "
            "   title COLLATE NOCASE",
            (folder_id,),
        )
        for r in cur.fetchall():
            d = dict(r)
            if not has_access and d.get("category") == _ADULT_CATEGORY:
                continue
            rows.append(d)
        cur.close()
    return {"folder_id": folder_id, "items": rows, "total": len(rows)}


@router.get("/phase1/uuid-coverage")
def phase1_uuid_coverage():
    """Per-table coverage stats for the Phase 1.5 UUID sweep.

    For each table that should have a uuid column, report:
      - total rows
      - rows with uuid stamped (should equal total)
      - missing-uuid count (should be 0 in healthy state)

    Read-only. Cheap. Used by the diagnostics page to confirm the
    column-add + backfill + trigger machinery is working end-to-end."""
    import sqlite3
    from krevon.db_util import connect_db
    from krevon.library_io import LibraryIO
    io = LibraryIO()
    targets = [
        "library_entries",
        "liquid_blocks",
        "schedule_decisions",
        "named_sequence",
        "sequence_entries",
        "station_slot_overrides",
    ]
    out = []
    with connect_db(io.db_path) as conn:
        cur = conn.cursor()
        for tbl in targets:
            try:
                cur.execute(f"SELECT COUNT(*) FROM {tbl}")
                total = cur.fetchone()[0]
                cur.execute(f"SELECT COUNT(*) FROM {tbl} WHERE uuid IS NOT NULL")
                with_uuid = cur.fetchone()[0]
                # Confirm trigger exists.
                cur.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type='trigger' AND tbl_name=? AND name LIKE '%uuid%'",
                    (tbl,),
                )
                has_trigger = cur.fetchone() is not None
                out.append({
                    "table": tbl,
                    "total_rows": total,
                    "rows_with_uuid": with_uuid,
                    "rows_missing_uuid": total - with_uuid,
                    "trigger_present": has_trigger,
                })
            except sqlite3.OperationalError as e:
                out.append({
                    "table": tbl,
                    "error": str(e),
                })
        cur.close()
    return {"tables": out}


@router.get("/phase1/summary")
def phase1_summary():
    """Aggregate counts for the Phase 1 identity tables. Read-only."""
    import json as _json  # noqa: F401  (used in folders endpoint below)
    import sqlite3
    from krevon.db_util import connect_db
    io = LibraryIO()
    out = {}
    with connect_db(io.db_path) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM library_entries")
        out["library_entries_total"] = cur.fetchone()[0]
        cur.execute("SELECT COUNT(*) FROM library_entries WHERE folder_id IS NOT NULL")
        out["entries_with_folder_id"] = cur.fetchone()[0]
        cur.execute(
            "SELECT COUNT(*) FROM library_entries "
            "WHERE folder_id IS NULL AND derived_tag IS NOT NULL"
        )
        out["entries_missing_folder_id_with_tag"] = cur.fetchone()[0]
        cur.execute("SELECT COUNT(*) FROM library_folders")
        out["library_folders_total"] = cur.fetchone()[0]
        cur.execute("SELECT COUNT(*) FROM library_shows")
        out["library_shows_total"] = cur.fetchone()[0]
        cur.execute("SELECT COUNT(*) FROM library_shows WHERE tmdb_show_id IS NOT NULL")
        out["library_shows_tmdb_anchored"] = cur.fetchone()[0]
        cur.execute("SELECT COUNT(*) FROM library_shows WHERE tmdb_show_id IS NULL")
        out["library_shows_folder_anchored"] = cur.fetchone()[0]
        cur.execute(
            "SELECT COUNT(DISTINCT derived_tag) FROM library_entries "
            "WHERE derived_tag IS NOT NULL"
        )
        out["distinct_derived_tags_on_entries"] = cur.fetchone()[0]
        cur.execute(
            "SELECT COUNT(*) FROM library_folders WHERE rename_history IS NOT NULL"
        )
        out["folders_with_rename_history"] = cur.fetchone()[0]
        cur.close()
    return out


@router.get("/phase1/folders")
def phase1_folders(request: Request,
                          category: Optional[str] = None,
                          search: Optional[str] = None):
    """List library_folders rows with entry counts.

    Optional `category` filter shows only folders whose dominant entry
    category matches (e.g. 'shows', 'movies', 'bumps').
    Optional `search` is a case-insensitive substring match on
    current_path or derived_tag.

    Adult-content gating (§13.7): folders whose dominant_category is
    'adult' (which covers both the Adult category-root and any deep
    folder full of adult content) are excluded from the response
    unless the caller has adult access. Asking explicitly for
    `category=adult` without access returns an empty list rather
    than 401 — same no-existence-leak pattern as the tags API.
    """
    import json as _json
    import sqlite3
    from krevon.db_util import connect_db
    has_access = caller_has_adult_access(request)
    if category == _ADULT_CATEGORY and not has_access:
        return {"folders": [], "total": 0}
    io = LibraryIO()
    rows = []
    with connect_db(io.db_path) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        sql = """
            SELECT lf.id,
                   lf.current_path,
                   lf.derived_tag,
                   lf.rename_history,
                   lf.first_seen_at,
                   lf.last_seen_at,
                   COUNT(le.id) AS entry_count,
                   (SELECT category FROM library_entries
                     WHERE folder_id = lf.id AND category IS NOT NULL
                     GROUP BY category
                     ORDER BY COUNT(*) DESC
                     LIMIT 1) AS dominant_category
              FROM library_folders lf
              LEFT JOIN library_entries le ON le.folder_id = lf.id
        """
        wheres = []
        params = []
        if search:
            wheres.append("(lf.current_path LIKE ? COLLATE NOCASE "
                          "OR lf.derived_tag LIKE ? COLLATE NOCASE)")
            like = f"%{search}%"
            params.extend([like, like])
        if wheres:
            sql += " WHERE " + " AND ".join(wheres)
        sql += " GROUP BY lf.id ORDER BY lf.current_path"
        cur.execute(sql, params)
        for r in cur.fetchall():
            d = dict(r)
            if category and d.get("dominant_category") != category:
                continue
            if (not has_access
                    and d.get("dominant_category") == _ADULT_CATEGORY):
                continue
            d["rename_history"] = (
                _json.loads(d["rename_history"]) if d.get("rename_history") else []
            )
            rows.append(d)
        cur.close()
    return {"folders": rows, "total": len(rows)}


@router.get("/phase1/shows")
def phase1_shows(anchor: Optional[str] = None,
                        search: Optional[str] = None):
    """List library_shows rows joined with their primary folder path.

    Optional `anchor` filter: 'tmdb' returns only TMDB-anchored rows,
    'folder' returns only folder-anchored rows.
    Optional `search` is a case-insensitive substring match on
    display_show_title.
    """
    import sqlite3
    from krevon.db_util import connect_db
    io = LibraryIO()
    rows = []
    with connect_db(io.db_path) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        sql = """
            SELECT ls.id,
                   ls.tmdb_show_id,
                   ls.display_show_title,
                   ls.fallback_key,
                   ls.primary_folder_id,
                   ls.first_seen_at,
                   ls.last_seen_at,
                   lf.current_path AS primary_folder_path,
                   (SELECT COUNT(*) FROM library_entries
                     WHERE folder_id = ls.primary_folder_id) AS folder_entry_count
              FROM library_shows ls
              LEFT JOIN library_folders lf ON lf.id = ls.primary_folder_id
        """
        wheres = []
        params = []
        if anchor == "tmdb":
            wheres.append("ls.tmdb_show_id IS NOT NULL")
        elif anchor == "folder":
            wheres.append("ls.tmdb_show_id IS NULL")
        if search:
            wheres.append("ls.display_show_title LIKE ? COLLATE NOCASE")
            params.append(f"%{search}%")
        if wheres:
            sql += " WHERE " + " AND ".join(wheres)
        sql += " ORDER BY ls.display_show_title"
        cur.execute(sql, params)
        for r in cur.fetchall():
            rows.append(dict(r))
        cur.close()
    return {"shows": rows, "total": len(rows)}


# --------------------------------------------------------------------
