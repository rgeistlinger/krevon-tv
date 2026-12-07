"""The PPV (pay-per-view) channel: the movie list a PPV channel offers,
its posters, renting and starting a movie on this box's player, the
weekly credits behind rentals, the admin pages' movie catalogue, and
streaming a rented movie to a phone or browser."""
from krevon import tmdb_image_cache
import logging
import mimetypes
import os
import pathlib
import sys
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel

from krevon.auth import require_capability
from krevon.station_manager import StationManager

from .tmdb_helper import get_tmdb_helper

router = APIRouter(prefix="/ppv", tags=["ppv"])

# Every message this module logs goes to one logger, so a PPV problem is
# one search in the logs.
_log = logging.getLogger("PPV_API")


def _discover_sidecar_subs(local_file_path):
    """For a local PPV file path, return a list of full URLs to its
    sidecar .srt/.vtt files (if any), or [] on any failure.

    HTTP-mode (master-direct) path: derive /media/subs URL from the
    /media/stream URL by string-replace. Fetch from master, return
    the absolute URLs the player can pass straight to `sub-add`.

    Local-mount path (legacy NFS / SMB): scan the directory locally
    and return file:// URLs. mpv accepts those for sub-add too.

    Always best-effort. The sidecars list is only used to pre-attach
    CC; failure means no CC, never blocks playback.
    """
    try:
        is_http = isinstance(local_file_path, str) and (
            local_file_path.startswith("http://")
            or local_file_path.startswith("https://")
        )
        if is_http:
            return _discover_sidecar_subs_http(local_file_path)
        if os.path.isfile(local_file_path):
            return _discover_sidecar_subs_local(local_file_path)
    except Exception as e:
        logging.getLogger("PPV_API").debug(
            "sidecar discovery failed for %s: %s", local_file_path, e
        )
    return []


def _discover_sidecar_subs_http(stream_url):
    """HTTP-mode discovery: ask master's /media/subs and fully-qualify
    each returned path against the same scheme/host."""
    import requests
    from urllib.parse import urlparse, urlunparse

    from krevon.media_path import is_master_url
    if "/media/stream/" not in stream_url or not is_master_url(stream_url):
        return []       # the media key goes to this TV's own server only
    subs_url = stream_url.replace("/media/stream/", "/media/subs/", 1)
    parsed = urlparse(stream_url)
    origin = urlunparse((parsed.scheme, parsed.netloc, "", "", "", ""))

    # Auth: on a player box, the secret that master will accept is
    # server_conf.cached_media_secret (synced from master at boot).
    # secrets_store.get_media_access_secret() returns this BOX's
    # own secret which master doesn't recognize. Fall back to the
    # local secret only when we're calling ourselves (master role)
    # — that path's used for sidecar attach on standalone master.
    secret = ""
    conf = {}
    try:
        conf = StationManager().server_conf or {}
    except Exception:
        pass
    is_player = conf.get("role") == "player"
    if is_player:
        # The refreshed cache file first: server_conf's copy can be
        # missing in this process, and the fall-through below then sent
        # the box's OWN secret — every TV Shows / PPV subtitle lookup on
        # a Linux player got a 401 (2026-10-02, Oz S05).
        try:
            from krevon.media_secret_refresh import _load_cached
            secret = (_load_cached()[1] or "").strip()
        except Exception:
            secret = ""
    if not secret:
        secret = (conf.get("cached_media_secret") or "").strip()
    if not secret and not is_player:
        try:
            from krevon.secrets_store import get_media_access_secret
            secret = get_media_access_secret() or ""
        except Exception:
            secret = ""

    headers = {"X-Krevon-Media-Auth": secret}
    r = requests.get(subs_url, headers=headers, timeout=5)
    if r.status_code != 200:
        logging.getLogger("PPV_API").warning(
            "sidecar discovery: master /media/subs returned %s for %s",
            r.status_code, subs_url
        )
        return []
    payload = r.json() or {}
    return [origin + s["url"] for s in (payload.get("subs") or []) if s.get("url")]


def _discover_sidecar_subs_local(local_path):
    """Local-mount discovery: list the directory and match basenames.
    Returns file:// URLs for matching sidecars. Mirrors the master
    /media/subs logic but server-local — used when the player has
    the file on a real filesystem (NFS/SMB)."""
    SUB_EXTS = ('.srt', '.vtt', '.ass', '.ssa', '.sub')
    directory = os.path.realpath(os.path.dirname(local_path))
    base = os.path.splitext(os.path.basename(local_path))[0]
    if not os.path.isdir(directory):
        return []
    found = []
    for entry in os.listdir(directory):
        if entry.startswith("."):
            continue
        entry_full = os.path.join(directory, entry)
        if not os.path.isfile(entry_full):
            continue
        entry_base, ext = os.path.splitext(entry)
        if ext.lower() not in SUB_EXTS:
            continue
        if entry_base == base or entry_base.startswith(base + "."):
            # "file://" + "C:\\..." is no URL; Windows gets a real one
            # (file:///C:/...). Linux and the Mac keep the form mpv has
            # always been given.
            found.append(pathlib.Path(entry_full).as_uri() if os.name == "nt"
                         else "file://" + entry_full)
    return sorted(found)

# ---------------------------------------------------------------------------
# What goes over the wire. The PPV page (static/ppv/ppv.js) and the Mac
# player (PPVRoutes.swift, which rewrites image_url) read these field names
# as they are, in this order; renaming one breaks every TV.
# ---------------------------------------------------------------------------

class NFOData(BaseModel):
    """A movie's three lines of text: title, a short info line (year,
    running time) and the synopsis, as a .nfo file beside it holds them."""
    title: str
    info: str
    description: str


class PPVContent(BaseModel):
    """One rentable movie on a PPV channel's list."""
    filename: str
    # What the page posts back to play_file: the library path, or the
    # file's path in the station's own folder.
    video_path: str
    nfo: NFOData | None = None
    # True only when the movie has its own .nfo, so the admin page can
    # mark it as hand-written.
    has_nfo: bool
    has_image: bool
    image_url: str | None = None
    # Wide 16:9 movie still used as the channel's ambient background
    # layer (the carousel browser blurs + dims it behind the poster).
    # Populated from library_entries.movie_backdrop_path when the movie
    # came through the universal library; None for legacy TMDB-fallback
    # entries, in which case the channel falls back to blurring the
    # poster as a low-fidelity replacement.
    backdrop_url: str | None = None
    rented: bool = False  # true if already purchased in the current week
    credits_cost: int = 1  # per-movie rental price from library.ppv_price
    entry_id: int | None = None  # library_entries.id when known — powers admin UI
    # library_entries.uuid — the watch-progress key: the channel asks for
    # the saved spot to offer Resume / Start over, and the player saves
    # the spot as you watch (2026-10-10, Hellraiser 4).
    entry_uuid: str | None = None
    genres: List[str] = []  # TMDB genre names for the on-TV genre filter


class PPVContentListResponse(BaseModel):
    """A PPV channel's whole list, with where it came from."""
    channel_number: int
    network_name: str
    content_dir: str
    content_count: int
    contents: List[PPVContent]


class PlayFileRequest(BaseModel):
    """The page's 'play this movie' request: the video_path it was given.
    The movie's library uuid lets the player save your spot as you watch,
    and resume_seconds starts there (0 or absent: from the top). Older
    pages send neither and play from the top, unrecorded (2026-10-10)."""
    file_path: str
    entry_uuid: str | None = None
    resume_seconds: float | None = None


class PlayFileResponse(BaseModel):
    """The answer to play_file once the player has the command."""
    success: bool
    message: str


# ---------------------------------------------------------------------------
# Files beside a movie
# ---------------------------------------------------------------------------

# What a station's own folder listing counts as a movie (compared in lower
# case).
VIDEO_EXTENSIONS = {".avi", ".flv", ".m4v", ".mkv", ".mov", ".mp4", ".webm", ".wmv"}
# A poster saved next to a movie, best first. The poster upload prints this
# list in its refusal, so it stays a list.
IMAGE_EXTENSIONS = [".jpg", ".jpeg", ".png"]
# Everything the poster route is willing to send at all.
_SERVABLE_PICTURES = frozenset({".jpg", ".jpeg", ".png", ".gif", ".webp"})


def _is_ppv_station(station: dict) -> bool:
    """PPV stations are web-type channels pointing at the built-in PPV
    browser page. We identify them by web_url containing 'ppv/ppv.html'."""
    if not station or station.get("network_type") != "web":
        return False
    url = station.get("web_url", "") or ""
    return "ppv/ppv.html" in url


def _escapes_folder(name: str) -> bool:
    """True for a name that, joined to a folder, could point outside it."""
    return ".." in name or "/" in name or "\\" in name


def _safe_filename(filename: str) -> str:
    """The file name as given, or a 400 if it could leave its folder."""
    if _escapes_folder(filename):
        raise HTTPException(status_code=400, detail="Invalid filename")
    return filename


def _nfo_beside(stem_path: str, fallback_title: str) -> Optional[NFOData]:
    """The .nfo next to a movie (`stem_path` is its path without the
    extension), or None when there is none or it cannot be read. An empty
    file still counts, titled with the movie's file name."""
    nfo_path = stem_path + ".nfo"
    if not os.path.exists(nfo_path):
        return None
    try:
        with open(nfo_path, "r", encoding="utf-8") as fh:
            first_three = [line.strip() for line in fh.readlines()[:3]]
        return NFOData(
            title=first_three[0] if first_three else fallback_title,
            info=first_three[1] if len(first_three) > 1 else "",
            description=first_three[2] if len(first_three) > 2 else "",
        )
    except Exception as e:
        _log.warning("Failed to read NFO file %s: %s", nfo_path, e)
        return None


class _FolderNames:
    """The names in each folder, listed once: checking a movie's poster
    and .nfo with a stat per name took ~7 network round trips a movie on
    a Windows server's Synology share — a minute for the PPV page's 202
    movies (2026-11-30). Matched the way the disk matches names:
    case-insensitively on Windows and the Mac, exactly on Linux."""

    _FOLD = sys.platform in ("win32", "darwin")

    def __init__(self):
        self._names: Dict[str, Optional[set]] = {}

    def exists(self, path: str) -> bool:
        folder, name = os.path.split(path)
        if folder not in self._names:
            try:
                listed = os.listdir(folder)
                self._names[folder] = {n.lower() if self._FOLD else n for n in listed}
            except OSError:
                self._names[folder] = None
        names = self._names[folder]
        if names is None:
            return os.path.exists(path)
        return (name.lower() if self._FOLD else name) in names


def _find_local_image(base_path: str, names: Optional["_FolderNames"] = None) -> Optional[str]:
    """The poster saved next to a movie (`base_path` is its path without
    the extension), trying the IMAGE_EXTENSIONS in order; None if none.
    `names` answers from one listing per folder (many movies at once)."""
    exists = names.exists if names is not None else os.path.exists
    for candidate in (base_path + ext for ext in IMAGE_EXTENSIONS):
        if exists(candidate):
            return candidate
    return None


def _parse_genres(raw) -> List[str]:
    """Parse the library_entries.genres column (JSON array string of
    genre names) into a list. Tolerates None / '' / malformed → []."""
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(g) for g in raw if g]
    try:
        import json as _json
        val = _json.loads(raw)
        if isinstance(val, list):
            return [str(g) for g in val if g]
    except (ValueError, TypeError):
        pass
    return []


def _write_nfo(nfo_path: str, title: str, info: str, description: str) -> None:
    """Write a 3-line NFO file atomically with 0644 permissions."""
    tmp = nfo_path + ".tmp"
    # Strip newlines that would break the 3-line format
    clean = lambda s: (s or "").replace("\n", " ").replace("\r", " ").strip()
    content = f"{clean(title)}\n{clean(info)}\n{clean(description)}\n"
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write(content)
    os.chmod(tmp, 0o644)
    os.replace(tmp, nfo_path)


def _remove_local_posters(base_path: str) -> List[str]:
    """Delete all sibling image files. Returns list of deleted paths."""
    removed = []
    for ext in IMAGE_EXTENSIONS:
        p = base_path + ext
        if os.path.exists(p):
            try:
                os.remove(p)
                removed.append(p)
            except OSError as e:
                logging.getLogger("PPV_API").warning("Failed to remove %s: %s", p, e)
    return removed


def _scan_via_library(station: dict, channel_number: int,
                      annotate_rented: bool = True) -> Optional[List[PPVContent]]:
    """Build a PPV content listing from library_entries instead of
    walking the disk on every request.

    The station's `library_filter` config controls what slice of the
    library this PPV channel renders:
        {"category": "movies"}                  ← the default
        {"tag": "ppv_movies"}
        {"category": "movies", "tag": "westerns"}

    Returns None when the library has no matching rows OR no
    library_filter is configured AND the legacy content_dir flow
    should kick in instead. Returns [] (empty list) when the filter
    is configured but legitimately matches no content.

    Local poster URLs are derived from realpath at this point — we
    didn't store them at scan time because the channel number isn't
    known to the scanner. Sibling .jpg/.png files become
    /ppv/image/{channel}/{file} URLs. TMDB CDN URLs in the library
    are passed through verbatim.
    """
    try:
        from krevon.library_io import LibraryIO
    except Exception:
        return None

    filt = station.get("library_filter")
    # Default-on for PPV stations without explicit config: assume
    # "all movies in the library." Stations that want something
    # narrower can set library_filter explicitly. Stations that
    # want the legacy disk-scan flow can set library_filter=null.
    if filt is None:
        filt = {"category": "movies"}
    elif not isinstance(filt, dict):
        # Unexpected shape — fall back to disk scan
        return None

    category = filt.get("category")
    tag = filt.get("tag")
    rows = LibraryIO().list_entries(category=category)
    # If the category lookup itself returns NOTHING, the library
    # likely hasn't been scanned (fresh install, mid-bring-up). Hand
    # off to the legacy disk-scan path so the station still works.
    if not rows:
        return None
    # PPV-only filter: the Movies library page lets users opt individual
    # movies in/out of PPV rental via a checkbox. PPV stations ALWAYS
    # respect that flag regardless of what library_filter specifies —
    # the user's per-movie choice is authoritative. Movies not flagged
    # stay in the library (scheduleable via programming overlay, genre
    # pools, sequences) but aren't rentable.
    #
    # Important: zero rows AFTER this filter is a LEGITIMATE empty
    # state — the admin actively un-flagged everything. Returning
    # None here would let the legacy disk-scan path serve EVERY
    # movie under content_dir (which has no ppv_available filter),
    # silently un-doing the admin's choice. Empty list is the right
    # answer.
    rows = [r for r in rows if r.get("ppv_available")]
    if tag:
        # Intersect with tag pool. Pull the tag's items via
        # ProgrammingIO and keep only library rows whose realpath
        # is in the tag's pool.
        try:
            from krevon.programming_io import ProgrammingIO
            pool_paths = {
                a["item_path"]
                for a in ProgrammingIO().get_items_for_tag(tag)
            }
            rows = [r for r in rows if r.get("path") in pool_paths]
        except Exception:
            pass

    if not rows:
        return []  # legitimate empty — do NOT fall back to disk scan

    rented_set = set()
    if annotate_rented:
        try:
            from krevon.ppv_credit_io import PPVCreditIO
            rented_set = PPVCreditIO().rented_filenames_this_week()
        except Exception as e:
            logging.getLogger("PPV_API").warning("rented annotation failed: %s", e)

    # In v1.5 universal-library mode, every PPV-eligible movie is
    # already a library_entries row with a canonical `path`
    # (e.g. "media/movies/Ginger.Snaps...mp4") and a master-side
    # absolute `realpath` (e.g. "/app/media/movies/Ginger...mp4").
    # Use those directly. The legacy station.content_dir field
    # (often "catalog/ppv" from the ppv.json template, pointing
    # nowhere on a clean install) is IGNORED — it predates the
    # universal library.
    #
    # This avoids two prior bugs that surfaced on the 2026-05-01
    # clean install on the server:
    #   - The existence guard checked os.path.join(content_dir,
    #     filename) which resolved to "catalog/ppv/<file>" —
    #     non-existent — so every row got `continue`d and the
    #     PPV channel rendered "no content available" even when
    #     library_entries had legitimately rentable movies.
    #   - The returned wire_path was built from content_dir's
    #     basename ("ppv"), producing "media/ppv/<file>" which
    #     points to nothing under master's library_roots. The
    #     player would then 404 on /media/stream/media/ppv/...
    movies: List[PPVContent] = []
    names = _FolderNames()
    for row in rows:
        realpath = row.get("realpath") or ""
        filename = os.path.basename(realpath)
        # Canonical wire path comes straight from the library row —
        # the scanner stamped it as "media/<root_basename>/<...>"
        # using the station's actual library_roots layout, which is
        # exactly what every player resolver expects.
        wire_path = row.get("path") or realpath
        # Existence guard against the file's REAL location, not a
        # legacy station.content_dir.
        if realpath and not names.exists(realpath):
            continue

        # Resolve poster URL: prefer a local sibling file (served via
        # /ppv/image/{ch}/{file}); fall back to whatever the library
        # stored (typically a TMDB CDN URL). Library scanner couldn't
        # build the channel-prefixed local URL because it doesn't
        # know channel numbers — we re-derive here.
        local_image = _find_local_image(os.path.splitext(realpath)[0], names)
        if local_image:
            img_ext = os.path.splitext(local_image)[1]
            base_name = os.path.splitext(filename)[0]
            image_url = f"/ppv/image/{channel_number}/{base_name}{img_ext}"
            has_image = True
        else:
            # The master's copy of a TMDB poster when there is one (the LAN,
            # and offline); otherwise the address as stored.
            image_url = tmdb_image_cache.local_url_for(row.get("image_url"))
            has_image = bool(image_url)

        nfo = NFOData(
            title=row.get("title") or filename,
            info=row.get("release_year") or "",
            description=row.get("description") or "",
        )
        # has_nfo flag preserved for the admin UI's "Manual" badge —
        # true only when the file has its own NFO (user-curated)
        nfo_path = os.path.splitext(realpath)[0] + ".nfo"
        has_nfo = names.exists(nfo_path)

        movies.append(PPVContent(
            filename=filename,
            video_path=wire_path,
            nfo=nfo,
            has_nfo=has_nfo,
            has_image=has_image,
            image_url=image_url,
            backdrop_url=tmdb_image_cache.local_url_for(row.get("movie_backdrop_path")) or None,
            rented=(filename in rented_set),
            credits_cost=int(row.get("ppv_price") or 1),
            entry_id=row.get("id"),
            entry_uuid=row.get("uuid"),
            genres=_parse_genres(row.get("genres")),
        ))

    # Rented first, then alphabetical within each group. Keeps the
    # carousel's "yeah I'm about to watch this" titles in plain view
    # without hunting. Unrented movies stay alphabetical among
    # themselves so nothing gets buried randomly.
    movies.sort(key=lambda m: (
        0 if m.rented else 1,
        (m.nfo.title if m.nfo else m.filename).upper(),
    ))
    return movies


def _resolve_ppv_station_and_video(channel_number: int, filename: str) -> tuple:
    """Look up the station by channel, validate PPV config, locate the
    video file on disk, and return (station, parent_dir, base_path).

    Resolution order:
      1. library_entries — if a movie row exists with realpath whose
         basename matches `filename`, use its realpath. This is the
         v1.5 universal-library path: works regardless of what the
         station's legacy `content_dir` field says.
      2. station.content_dir + filename — legacy fallback for
         installs where movies live in a per-station folder rather
         than library_roots.movies.

    Raises HTTPException(404) when the file can't be located via
    either path. The returned `parent_dir` is the directory the file
    actually lives in (used by callers to write sibling NFO / poster
    files next to it). `base_path` is the file path with extension
    stripped (used to derive .nfo / .jpg sibling names).

    Until 2026-05-01 this helper required station.content_dir to
    exist as a real directory — a clean install with the default
    "catalog/ppv" content_dir would fail every PPV admin endpoint
    (set/clear metadata, upload poster, play file).
    """
    _safe_filename(filename)
    station = StationManager().station_by_channel(channel_number)
    if station is None:
        raise HTTPException(status_code=404, detail=f"Channel {channel_number} not found")
    if not _is_ppv_station(station):
        raise HTTPException(status_code=400, detail=f"Channel {channel_number} is not a PPV station")

    # 1. library_entries lookup — the v1.5 path of record.
    try:
        from krevon.library_io import LibraryIO
        rows = LibraryIO().list_entries(category="movies", limit=0)
    except Exception:
        rows = []
    for row in rows:
        rp = row.get("realpath") or ""
        if rp and os.path.basename(rp) == filename and os.path.isfile(rp):
            return station, os.path.dirname(rp), os.path.splitext(rp)[0]

    # 2. Legacy content_dir fallback.
    content_dir = station.get("content_dir")
    if content_dir and os.path.isdir(content_dir):
        video_path = os.path.join(content_dir, filename)
        if os.path.isfile(video_path):
            return station, content_dir, os.path.splitext(video_path)[0]

    raise HTTPException(status_code=404, detail=f"File not found: {filename}")


def _invalidate_tmdb_cache(basename: str) -> None:
    """Drop the TMDB cache for this filename base so a future scan re-hits
    the live API (only relevant if user clears manual metadata)."""
    try:
        helper = get_tmdb_helper()
        cache_path = helper._get_cache_path(basename)
        if cache_path.exists():
            cache_path.unlink()
    except Exception as e:
        logging.getLogger("PPV_API").warning("TMDB cache invalidation failed for %s: %s", basename, e)


def _listing(channel_number: int, network_name: str, content_dir: str,
             movies: List[PPVContent]) -> PPVContentListResponse:
    """The answer to GET /ppv/{channel}, whichever source filled it."""
    return PPVContentListResponse(channel_number=channel_number, network_name=network_name,
                                  content_dir=content_dir, content_count=len(movies),
                                  contents=movies)


def _rented_this_week() -> set:
    """File names already rented this week, for the 'rented' badge. A
    ledger problem only costs the badge, never the list."""
    try:
        from krevon.ppv_credit_io import PPVCreditIO
        return PPVCreditIO().rented_filenames_this_week()
    except Exception as e:
        _log.warning("rented annotation failed: %s", e)
        return set()


def _online_details(name: str) -> Optional[dict]:
    """TMDB's match for a movie's file name, when a TMDB key is set up.
    The helper itself pulls the year out of the name and tidies it."""
    tmdb = get_tmdb_helper()
    return tmdb.search_movie(name) if tmdb.is_configured() else None


def _folder_movie(channel_number: int, folder: str, filename: str,
                  rented: set) -> PPVContent:
    """One movie from a station's own folder: its .nfo and poster when it
    has them, TMDB's title, synopsis and poster for what it lacks, and
    otherwise just its file name."""
    video_path = os.path.join(folder, filename)
    stem_path = os.path.splitext(video_path)[0]
    name = os.path.splitext(filename)[0]

    nfo = _nfo_beside(stem_path, name)
    poster = _find_local_image(stem_path)
    image_url = None
    if poster is not None:
        image_url = f"/ppv/image/{channel_number}/{name}{os.path.splitext(poster)[1]}"

    online = _online_details(name) if nfo is None or poster is None else None

    has_nfo = nfo is not None
    if not has_nfo:
        if online:
            nfo = NFOData(title=online.get("title", name),
                          info=(online.get("release_date") or "")[:4],
                          description=online.get("overview", ""))
            _log.info("Using TMDB metadata for %s", name)
        else:
            nfo = NFOData(title=name, info="", description="")

    has_image = poster is not None
    if not has_image and online and online.get("poster_url"):
        image_url, has_image = online["poster_url"], True
        _log.info("Using TMDB poster for %s", name)

    return PPVContent(filename=filename, video_path=video_path, nfo=nfo,
                      has_nfo=has_nfo, has_image=has_image, image_url=image_url,
                      rented=filename in rented)


def _content_dir_listing(station: dict, channel_number: int) -> PPVContentListResponse:
    """The list from the station's own content_dir: what a PPV channel
    shows before the library has any movies (a fresh install that has not
    scanned yet). No folder set (a new install's PPV channel has none) is
    an empty list, so the page says there is nothing to rent yet; a folder
    that is set must exist. The movies come back in title order."""
    folder = station.get("content_dir")
    if not folder:
        return _listing(channel_number, station.get("network_name", "Unknown"), "", [])
    if not os.path.exists(folder):
        raise HTTPException(status_code=404,
                            detail=f"Content directory '{folder}' not found")
    if not os.path.isdir(folder):
        raise HTTPException(status_code=400,
                            detail=f"Content path '{folder}' is not a directory")

    rented = _rented_this_week()
    try:
        movies = []
        for filename in sorted(os.listdir(folder)):
            if os.path.splitext(filename)[1].lower() not in VIDEO_EXTENSIONS:
                continue
            if os.path.isdir(os.path.join(folder, filename)):
                continue
            movies.append(_folder_movie(channel_number, folder, filename, rented))
        movies.sort(key=lambda m: (m.nfo.title if m.nfo else m.filename).upper())
        return _listing(channel_number, station.get("network_name", "Unknown"), folder, movies)
    except Exception as e:
        _log.error("Error reading content directory %s: %s", folder, e)
        raise HTTPException(status_code=500,
                            detail=f"Failed to read content directory: {e}")


@router.get("/{channel_number}", response_model=PPVContentListResponse)
async def get_ppv_content(request: Request, channel_number: int, variation: Optional[str] = None):
    """The movies a PPV channel offers, for the PPV page and the Mac player.

    The library is the source: every movie flagged for PPV, narrowed by the
    station's optional `library_filter` (default: all movies), rentals of
    this week first, with no disk walk or TMDB call per request. Only when
    the library has no movies yet does the station's own content_dir get
    listed instead. A player box asks the master, so every TV shows the
    master's titles and posters without a TMDB key of its own. `variation`
    is accepted from older pages and not used.
    """
    from krevon.server.api._master_proxy import proxy_get_to_master_if_player
    from_master = await proxy_get_to_master_if_player(request)
    if from_master is not None:
        return from_master

    station = StationManager().station_by_channel(channel_number)
    if station is None:
        raise HTTPException(status_code=404, detail=f"Channel {channel_number} not found")

    # Disk checks per movie: off the event loop (2026-11-30, see
    # _FolderNames).
    from starlette.concurrency import run_in_threadpool
    movies = await run_in_threadpool(_scan_via_library, station, channel_number)
    if movies is None:
        return await run_in_threadpool(_content_dir_listing, station, channel_number)
    return _listing(channel_number, station.get("network_name", ""),
                    station.get("content_dir") or "", movies)


def _poster_beside_library_movie(filename: str) -> Optional[str]:
    """The picture `filename` next to the library movie of the same name
    (Alien.jpg belongs to Alien.mkv). The first movie with that name
    decides: no picture beside it means None, without looking further."""
    stem = os.path.splitext(filename)[0]
    try:
        from krevon.library_io import LibraryIO
        for row in LibraryIO().list_entries(category="movies"):
            movie = row.get("realpath") or ""
            if movie and os.path.splitext(os.path.basename(movie))[0] == stem:
                picture = os.path.join(os.path.dirname(movie), filename)
                return picture if os.path.isfile(picture) else None
    except Exception as e:
        _log.warning("library lookup for poster %s failed: %s", filename, e)
    return None


def _poster_in_content_dir(station: dict, filename: str) -> Optional[str]:
    """The picture in the station's own content_dir, for a movie the
    library does not have."""
    folder = station.get("content_dir")
    if folder and os.path.isdir(folder):
        picture = os.path.join(folder, filename)
        if os.path.isfile(picture):
            return picture
    return None


@router.get("/image/{channel_number}/{filename}")
async def get_ppv_image(request: Request, channel_number: int, filename: str):
    """A movie's poster, by the name the listing gave it
    (/ppv/image/{channel}/{movie name}.{jpg|png|...}). Only picture files,
    only by plain name, cached by browsers for an hour. A player box asks
    the master: the posters people chose live beside the master's files.
    """
    from krevon.server.api._master_proxy import proxy_get_to_master_if_player
    from_master = await proxy_get_to_master_if_player(request)
    if from_master is not None:
        return from_master

    station = StationManager().station_by_channel(channel_number)
    if station is None:
        raise HTTPException(status_code=404, detail=f"Channel {channel_number} not found")
    if os.path.splitext(filename)[1].lower() not in _SERVABLE_PICTURES:
        raise HTTPException(status_code=400, detail="Only image files are allowed")
    if _escapes_folder(filename):
        raise HTTPException(status_code=400, detail="Invalid filename")

    picture = (_poster_beside_library_movie(filename)
               or _poster_in_content_dir(station, filename))
    if picture is None:
        raise HTTPException(status_code=404, detail=f"Image '{filename}' not found")
    return FileResponse(
        picture,
        media_type=mimetypes.guess_type(picture)[0] or "application/octet-stream",
        headers={"Cache-Control": "public, max-age=3600"},
    )


def _resume_context(request: Request, play_request: "PlayFileRequest") -> dict:
    """Watch-progress context for the tuner — the same keys TV Shows'
    play-native sends (entry_uuid / resume_seconds / user_id /
    duration_seconds / db_path), so the player resumes the rental where
    you left off and saves your spot as you watch. Empty when the movie
    or the household user can't be resolved: it then plays from the top,
    unrecorded, as before."""
    try:
        from krevon import auth as kauth
        from krevon.server.api.watch_progress import _db_path
        user = kauth.current_user_or_player_local(request)
        if user is None:
            return {}
        db_path = _db_path()
        uuid = (play_request.entry_uuid or "").strip() or None
        duration = None
        from krevon.db_util import connect_db
        with connect_db(db_path) as conn:
            if uuid:
                row = conn.execute("SELECT uuid, duration FROM library_entries "
                                   "WHERE uuid = ?", (uuid,)).fetchone()
            else:
                row = conn.execute(
                    "SELECT uuid, duration FROM library_entries WHERE path = ? "
                    "OR realpath = ? LIMIT 1",
                    (play_request.file_path, play_request.file_path)).fetchone()
        if not row or not row[0]:
            return {}
        uuid, duration = row[0], row[1]
        resume = max(0.0, float(play_request.resume_seconds or 0))
        return {"entry_uuid": uuid, "resume_seconds": resume,
                "user_id": user.id, "db_path": db_path,
                "duration_seconds": float(duration) if duration else None}
    except Exception as e:  # noqa: BLE001
        logging.getLogger("PPV_API").info("PPV resume context: %s", e)
        return {}


def _is_stream_url(path) -> bool:
    """True when the movie is reached over HTTP (a TV streaming straight
    from the master) rather than as a file on this box."""
    return isinstance(path, str) and path.startswith(("http://", "https://"))


def _charge_for(movie_path: str) -> None:
    """Take a credit for the movie, or none for a second showing in the
    same week. Out of credits is 402; a master that cannot be reached to
    check is 503, so the page can say 'try again' instead of 'no credits'.
    Any other trouble in the credit system lets the movie play. The ledger
    keys on the master-side file name, so the master and every TV agree
    whatever each one's own mount is called."""
    from krevon.ppv_credit_io import PPVCreditIO, InsufficientCredits, MasterUnreachable
    try:
        PPVCreditIO().try_purchase(os.path.basename(movie_path))
    except InsufficientCredits as e:
        raise HTTPException(status_code=402, detail=str(e))
    except MasterUnreachable as e:
        raise HTTPException(
            status_code=503,
            detail=("Cannot reach the master server to verify credits. "
                    "Check your network connection and try again. "
                    f"({e})"),
        )
    except Exception as e:
        _log.warning("Credit gate error for %s: %s", movie_path, e)


@router.post("/{channel_number}/play_file", response_model=PlayFileResponse)
def play_file(channel_number: int, play_request: PlayFileRequest, request: Request):
    """Rent a movie and start it on this box's player.

    A headless master has no player to start it on and would still take
    the credit, so it refuses. The page posts the path the listing gave
    (the master's); this box plays its own copy of that file, or streams
    it from the master, so the path is translated first and only a local
    file is checked for. The player gets the movie's subtitle files, a
    'ppv' marker (the web remote shows its transport buttons only during
    PPV) and, when known, where to resume and whose spot to save.
    """
    from krevon.server.api.role_guard import require_local_player
    require_local_player()

    if StationManager().station_by_channel(channel_number) is None:
        raise HTTPException(status_code=404, detail=f"Channel {channel_number} not found")

    from krevon import media_path
    asked_for = play_request.file_path
    # A library path, as the listing gives it; never an address of the
    # caller's choosing (release review 2026-12-04).
    if _is_stream_url(asked_for) and not media_path.is_master_url(asked_for):
        raise HTTPException(status_code=400, detail="Not a movie from this library")
    playable = media_path.resolve_library_path(asked_for)
    if not _is_stream_url(playable) and not os.path.exists(playable):
        raise HTTPException(status_code=404,
                            detail=f"File not found: {playable} (from {asked_for})")

    _charge_for(asked_for)

    # Subtitles first: a stream URL gives the player no folder to look in.
    subtitles = _discover_sidecar_subs(playable)
    player_queue = request.app.state.player_command_queue
    command = {"command": "play_file", "file_path": playable,
               "content_type": "ppv", "sidecar_subs": subtitles}
    command.update(_resume_context(request, play_request))

    try:
        _log.info("Sending play command for file: %s", asked_for)
        player_queue.put(command)
        _log.info("Successfully queued play command for: %s", asked_for)
    except Exception as e:
        _log.error("Error sending play command: %s", e)
        raise HTTPException(status_code=500, detail=f"Failed to send play command: {e}")
    return PlayFileResponse(success=True,
                            message=f"Play command sent for: {os.path.basename(asked_for)}")


# The remote keys the PPV page acts on. Kept a set so the refusal below
# lists them as it always has.
_PPV_WEB_KEYS = {"PageUp", "PageDown", "Enter"}


@router.post("/{channel_number}/key/{key_name}")
def send_key(channel_number: int, key_name: str, request: Request):
    """Hand a remote key to the PPV page showing on this box (page through
    the movies, or choose one). A headless master shows no page, so it
    refuses rather than drop the key silently."""
    from krevon.server.api.role_guard import require_local_player
    require_local_player()

    if key_name not in _PPV_WEB_KEYS:
        raise HTTPException(status_code=400, detail=f"Key must be one of: {_PPV_WEB_KEYS}")
    player_queue = request.app.state.player_command_queue
    try:
        player_queue.put({"command": "web_key", "key": key_name})
    except Exception as e:
        # The queue is gone: the player is shutting down or never started.
        raise HTTPException(status_code=500, detail=str(e)) from e
    return {"success": True, "key": key_name}


# ===========================================================================
# PPV Credit System — weekly movie allowance, refunds, admin bonus grants.
# Reads/writes via krevon.ppv_credit_io; admin actions gated by a 4-digit
# PIN stored in runtime/secrets.json. Rate-limited to prevent brute force.
# ===========================================================================

import time as _time
import threading as _threading

# PPV PIN rate-limit via the shared AttemptLimiter primitive
# (krevon/server/api/_rate_limit.py). 5 wrong attempts within a 60s
# window → 60s lockout. Same shape as the adult-PIN limiter.
from krevon.server.api._rate_limit import AttemptLimiter as _AttemptLimiter

_PPV_PIN_LIMIT = _AttemptLimiter(
    max_failures=5,
    window_seconds=60,
    lockout_seconds=60,
    name="failed PPV PIN attempt",
)


def _check_pin_rate_limit(ip: str) -> None:
    """Raise 429 if this IP is currently locked out."""
    _PPV_PIN_LIMIT.check(ip)


def _record_pin_failure(ip: str) -> None:
    _PPV_PIN_LIMIT.record(ip, ok=False)


def _client_ip(request: Request) -> str:
    # Delegate to the shared CF-aware extractor so the PPV-PIN brute-force
    # limiter keys on the real remote client (CF-Connecting-IP) and not the
    # shared cloudflared tunnel hop. (Review pass 3, #15.)
    from krevon.server.api._rate_limit import client_ip as _shared_client_ip
    return _shared_client_ip(request)


class BonusRequest(BaseModel):
    pin: str
    amount: int
    note: Optional[str] = None


class TryPurchaseRequest(BaseModel):
    filename: str


class FinalizeWatchRequest(BaseModel):
    filename: str
    watched_seconds: float
    # When the watch ended (player clock) — a finalize queued through an
    # outage is judged at its end, not at replay (wide review S9).
    ended_at: Optional[str] = None
    purchase_id: Optional[int] = None


class VerifyPinRequest(BaseModel):
    pin: str


class SetPinRequest(BaseModel):
    current_pin: Optional[str] = None  # ignored on first-time setup
    new_pin: str


class CreditsSettingsRequest(BaseModel):
    enabled: bool


@router.get("/credits/status")
def ppv_credits_status():
    """Current week credit standing + flag indicating whether the admin
    PIN has been configured yet. Polled by the TV PPV browser and the
    web portal widget."""
    from krevon.ppv_credit_io import PPVCreditIO
    from krevon.secrets_store import has_ppv_pin
    status = PPVCreditIO().week_status()
    status["pin_configured"] = has_ppv_pin()
    return status


@router.get("/credits/history")
def ppv_credits_history(limit: int = 100):
    """Recent purchases, refunds, and bonus grants, newest first."""
    from krevon.ppv_credit_io import PPVCreditIO
    return {"entries": PPVCreditIO().history(limit=max(1, min(500, limit)))}


@router.get("/credits/rented")
def ppv_credits_rented():
    """Set of filenames purchased (and not refunded) this week.

    Used by player boxes (role=player) so their movie listings can
    show the "Rented" badge for movies bought from any TV in the
    household. The local DB on a player has no purchase rows of its
    own — all writes forward here — so without this endpoint a
    player's listing would never mark anything as rented and the
    free-replay shortcut in is_rented() would always miss.

    Returns a JSON list rather than a set so it serializes cleanly.

    Each `purchases` row is enriched with `title` + `image_url`
    +`show_poster_url` joined from library_entries so the master
    dashboard's Active PPV Rentals rail can render proper movie
    titles + poster art instead of the raw filename. Joins on
    basename(realpath) since that's what the ledger keys on.
    """
    from krevon.ppv_credit_io import PPVCreditIO
    io = PPVCreditIO()
    purchases = io.refundable_purchases()

    # Enrich purchases with library metadata. One DB scan over all
    # the purchase filenames at once — same connection-sharing pattern
    # used by /system/now-showing.
    if purchases:
        try:
            from krevon import db_util
            from krevon.library_io import LibraryIO
            db_path = LibraryIO().db_path
            wanted = {p["filename"]: p for p in purchases if p.get("filename")}
            with db_util.connect_db(db_path) as conn:
                cur = conn.cursor()
                # SQLite doesn't have a built-in basename(); use a LIKE
                # query against realpath OR path. Cheap because the set
                # of rented filenames is tiny (≤ 5/week per the credit
                # cap) and library_entries is indexed.
                for fname in list(wanted.keys()):
                    cur.execute(
                        "SELECT title, image_url, show_poster_url, "
                        "       season_poster_url, episode_still_path "
                        "FROM library_entries "
                        "WHERE realpath LIKE ? OR path LIKE ? "
                        "LIMIT 1",
                        (f"%/{fname}", f"%/{fname}"),
                    )
                    row = cur.fetchone()
                    if row is None:
                        continue
                    title, image_url, show_poster_url, season_poster_url, episode_still = row
                    pp = wanted[fname]
                    if title:
                        pp["title"] = title
                    # Prefer the largest art the library has for this
                    # entry. image_url is usually populated on movies;
                    # show_poster_url for TV; episode_still is fallback.
                    cover = (image_url or show_poster_url
                             or season_poster_url or episode_still)
                    if cover:
                        pp["image_url"] = cover
                cur.close()
        except Exception as e:
            logging.getLogger("PPV_API").warning(
                "ppv credits/rented enrichment failed: %s", e,
            )

    return {
        "filenames": sorted(io.rented_filenames_this_week()),
        "purchases": purchases,
    }


@router.post("/credits/settings", dependencies=[Depends(require_capability("system.ppv"))])
def ppv_credits_settings(body: CreditsSettingsRequest):
    """Admin toggle for the PPV credit ledger. When `enabled` is false
    the try_purchase / finalize_watch paths short-circuit (no debit, no
    402, no refund arithmetic) and the portal hides its credits widget
    + rent/refund affordances. Existing purchase rows are preserved
    across flips so history stays intact.
    """
    from krevon.server.api.role_guard import require_master
    require_master()

    # Process-wide locked atomic write via StationIO.update_main_config
    # (Second review 2026-05-13).
    try:
        from krevon.station_io import StationIO
        StationIO().update_main_config(
            lambda cfg: cfg.__setitem__("ppv_credits_enabled", bool(body.enabled))
        )
    except Exception:
        raise HTTPException(status_code=500, detail="Save failed. See server logs for details.")

    # Reload server_conf so next request sees the new value without a
    # restart. _reload_stations() only refreshes the station list — it
    # doesn't touch server_conf, which is populated by load_main_config.
    try:
        from krevon.station_manager import StationManager
        sm = StationManager()
        if hasattr(sm, "load_main_config"):
            sm.load_main_config()
    except Exception:
        pass

    return {"ok": True, "enabled": bool(body.enabled)}


@router.post("/credits/verify-pin")
def ppv_credits_verify_pin(body: VerifyPinRequest, request: Request):
    """Does this PIN match the stored one? Rate-limited."""
    from krevon.secrets_store import verify_ppv_pin
    ip = _client_ip(request)
    _check_pin_rate_limit(ip)
    ok = verify_ppv_pin(body.pin)
    if not ok:
        _record_pin_failure(ip)
    return {"valid": bool(ok)}


@router.put("/credits/pin")
def ppv_credits_set_pin(body: SetPinRequest, request: Request):
    """Set or change the admin PIN. On first-time setup (no PIN stored
    yet) current_pin is ignored; subsequent calls require it to match."""
    from krevon.server.api.role_guard import require_master
    require_master()
    from krevon.secrets_store import get_ppv_pin, set_ppv_pin
    ip = _client_ip(request)
    stored = get_ppv_pin()
    if stored is None:
        # The first PIN is chosen by someone allowed to change the PPV
        # settings, not by whoever reaches the page first.
        require_capability("system.ppv")(request)
    else:
        _check_pin_rate_limit(ip)
        if body.current_pin != stored:
            _record_pin_failure(ip)
            # 403, not 401: a 401 makes the portal sign its user out.
            raise HTTPException(status_code=403, detail="Current PIN is incorrect")
    try:
        set_ppv_pin(body.new_pin)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "configured": True}


@router.post("/credits/bonus")
def ppv_credits_bonus(body: BonusRequest, request: Request):
    """Grant bonus credits for the current week. Requires a valid PIN.
    Amount can be negative to revoke."""
    from krevon.server.api.role_guard import require_master
    require_master()
    from krevon.ppv_credit_io import PPVCreditIO
    from krevon.secrets_store import has_ppv_pin, verify_ppv_pin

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
        status = PPVCreditIO().grant_bonus(body.amount, note=body.note)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "status": status}


def require_household_renter(request: Request, capability: str) -> None:
    """Who may charge or refund a rental credit: a paired TV (its
    X-Krevon-Player-Token), this box's own on-TV page, or a signed-in
    person with `capability` (an admin always has it). While a household
    has TV pairing switched off, a device on the home network still
    passes, as it does for the TVs' other calls to the server. Anyone
    else: 401 when nobody is signed in, 403 for a signed-in person
    without the capability."""
    from krevon import auth, player_pairing, request_trust
    if player_pairing.player_from_request(request) is not None:
        return
    user = auth.current_user_from_request(request)
    if user is not None:
        if user.has_capability(capability):
            return
        raise HTTPException(status_code=403,
                            detail=f"missing capability: {capability}")
    if request_trust.is_local_webview(request):
        return
    if not player_pairing.enforced() and request_trust.is_lan_request(request):
        return
    raise HTTPException(status_code=401,
                        detail="Sign in, or rent from a paired TV.")


def _rentable_movie(filename: str) -> bool:
    """A movie a PPV channel offers: a library movie of that file name, or
    a file in a PPV station's own content_dir (a library not scanned yet)."""
    from krevon.ppv_credit_io import PPVCreditIO
    if _escapes_folder(filename or ""):
        return False
    if PPVCreditIO().library_has(filename):
        return True
    try:
        stations = list(StationManager().stations or [])
    except Exception:  # noqa: BLE001
        stations = []
    for station in stations:
        folder = station.get("content_dir") if _is_ppv_station(station) else None
        if folder and os.path.isfile(os.path.join(folder, filename)):
            return True
    return False


@router.post("/credits/try-purchase")
def ppv_credits_try_purchase(body: TryPurchaseRequest, request: Request):
    """Player→master forwarding endpoint: charge a credit for a movie.
    Returns 200 with purchase result, or 402 if out of credits.
    The player calls this from PPVCreditIO.try_purchase() when role=player.
    Only for a paired TV or someone allowed to rent, and only for a movie
    of this library (404 otherwise, nothing charged)."""
    require_household_renter(request, "premium.ppv.rent")
    from krevon.ppv_credit_io import PPVCreditIO, InsufficientCredits
    io = PPVCreditIO()
    # A player box hands the purchase to the master, which checks the
    # name against its own library.
    if io._master_url() is None and not _rentable_movie(body.filename):
        raise HTTPException(status_code=404, detail="Not a movie from this library")
    try:
        return io.try_purchase(body.filename)
    except InsufficientCredits as e:
        raise HTTPException(status_code=402, detail=str(e))


@router.post("/credits/finalize-watch")
def ppv_credits_finalize_watch(body: FinalizeWatchRequest, request: Request):
    """Player→master forwarding endpoint: record watch duration and
    auto-refund if the user bailed within the grace period."""
    require_household_renter(request, "premium.ppv.rent")
    from krevon.ppv_credit_io import PPVCreditIO
    return PPVCreditIO().finalize_watch(body.filename, body.watched_seconds,
                                        ended_at=body.ended_at,
                                        purchase_id=body.purchase_id)


class AdminRefundRequest(BaseModel):
    filename: str


@router.post("/credits/admin-refund", dependencies=[Depends(require_capability("system.ppv"))])
def ppv_credits_admin_refund(body: AdminRefundRequest):
    """Master-only: admin-triggered refund for any active rental
    regardless of grace window. Called from the PPV admin page's
    movie popup. Idempotent — a movie not currently rented returns
    ok=False + reason='not_rented_this_week'."""
    from krevon.server.api.role_guard import require_master
    require_master()
    from krevon.ppv_credit_io import PPVCreditIO
    return PPVCreditIO().admin_refund(body.filename)


@router.put("/library/movies/{entry_id}/ppv-price", dependencies=[Depends(require_capability("system.ppv"))])
async def ppv_set_movie_price(entry_id: int, request: Request):
    """Master-only: set per-movie rental price override. Body:
    {"price": <int>=1}. Floor is 1 credit — free rentals aren't a
    thing (and would skip the weekly-budget enforcement entirely).
    Thin wrapper around LibraryIO's update; lives under /ppv/ for
    discoverability alongside the admin popup's other calls."""
    from krevon.server.api.role_guard import require_master
    require_master()
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Body must be JSON object.")
    if not isinstance(body, dict) or "price" not in body:
        raise HTTPException(status_code=400, detail='Expected {"price": int} body.')
    try:
        price = int(body["price"])
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="price must be an integer")
    if price < 1:
        raise HTTPException(status_code=400, detail="price must be at least 1")
    from krevon.library_io import LibraryIO
    ok = LibraryIO().set_ppv_price(entry_id, price)
    if not ok:
        raise HTTPException(
            status_code=404,
            detail=f"No movie with id={entry_id} (or it isn't category=movies)",
        )
    return {"ok": True, "id": entry_id, "ppv_price": price}


# ===========================================================================
# PPV Movies management — powers the /static/ppv_movies.html editor.
# These endpoints let the user review every PPV movie across all PPV
# stations, see match quality, re-search TMDB with a custom query, and
# save metadata (NFO + poster) back into the content_dir so the PPV
# browser picks it up on the next scan.
# ===========================================================================

class PPVMovieEntry(BaseModel):
    channel_number: int
    network_name: str
    filename: str
    video_path: str
    nfo: Optional[NFOData] = None
    has_nfo: bool = False
    has_image: bool = False
    image_url: Optional[str] = None
    match_source: str  # "nfo" | "tmdb" | "filename"
    # Admin-view plumbing — library_entries.id and ppv_price for the
    # popup's price/refund controls. Optional because the legacy
    # disk-scan flow doesn't know either. Rental state comes from a
    # separate fetch so it's always fresh.
    entry_id: Optional[int] = None
    credits_cost: int = 1
    rented: bool = False
    duration: Optional[float] = None
    # TMDB genres (name strings) for the genre filter. Empty list when
    # not yet backfilled or the title has no TMDB genres.
    genres: List[str] = []


class PPVAllMoviesResponse(BaseModel):
    total: int
    movies: List[PPVMovieEntry]


class TMDBSearchRequest(BaseModel):
    query: str
    year: Optional[int] = None
    limit: Optional[int] = 10


class PPVMetadataRequest(BaseModel):
    title: str
    info: str = ""
    description: str = ""
    # If set, download from TMDB and save as the local poster. Takes
    # precedence over any currently-saved local image.
    poster_url: Optional[str] = None


@router.get("/movies/all", response_model=PPVAllMoviesResponse)
async def list_all_ppv_movies(request: Request):
    """Return every movie across every PPV station, tagged with match
    source so the editor UI can filter by match quality.

    On player boxes, proxies to master so the PPV Movies admin page
    surfaces the same enriched data as master (titles, descriptions,
    posters, match-source counts)."""
    from krevon.server.api._master_proxy import proxy_get_to_master_if_player
    proxied = await proxy_get_to_master_if_player(request)
    if proxied is not None:
        return proxied
    # The disk work runs off the event loop: it held every other request
    # of the server while it ran (2026-11-30).
    from starlette.concurrency import run_in_threadpool
    return await run_in_threadpool(_all_ppv_movies_here)


def _all_ppv_movies_here():
    station_manager = StationManager()
    all_entries: List[PPVMovieEntry] = []
    names = _FolderNames()

    # Pre-fetch the library-side metadata we need to build admin rows:
    # the set of rentable basenames (ppv_available filter) AND a
    # basename→(entry_id, ppv_price) map so the popup can show + save
    # prices and trigger admin refunds without a second roundtrip.
    library_by_basename: Dict[str, Dict[str, Any]] = {}
    try:
        from krevon.library_io import LibraryIO
        for row in LibraryIO().list_entries(category="movies"):
            rp = row.get("realpath") or ""
            if not rp:
                continue
            library_by_basename[os.path.basename(rp)] = {
                "id": row.get("id"),
                "ppv_price": int(row.get("ppv_price") or 1),
                "ppv_available": bool(row.get("ppv_available")),
            }
        rentable_basenames = {
            bn for bn, meta in library_by_basename.items() if meta["ppv_available"]
        }
    except Exception as e:
        logging.getLogger("PPV_API").warning(
            "library lookup for PPV admin page failed; showing all movies: %s", e,
        )
        rentable_basenames = None  # None = unknown, fall back to showing all
        library_by_basename = {}

    # Fetch the user's currently-rented set once so we can mark rows
    # rented and enable the admin-refund button in the popup.
    rented_set: set = set()
    try:
        from krevon.ppv_credit_io import PPVCreditIO
        rented_set = PPVCreditIO().rented_filenames_this_week()
    except Exception as e:
        logging.getLogger("PPV_API").warning("rented lookup failed: %s", e)

    # v1.5 path: enumerate from library_entries directly. The legacy
    # loop (walk station.content_dir on each PPV station) only worked
    # when stations had a real per-station folder of movies — on a
    # universal-library install every station shares
    # /app/media/movies and the legacy content_dir is the now-vestigial
    # "catalog/ppv" template default that doesn't exist on disk.
    # Pick a representative PPV station for channel_number /
    # network_name labelling; the admin page displays one row per
    # movie regardless of how many PPV channels surface it.
    representative_ppv = None
    for station in station_manager.stations:
        if _is_ppv_station(station):
            representative_ppv = station
            break

    try:
        from krevon.library_io import LibraryIO
        movies_rows = LibraryIO().list_entries(category="movies")
    except Exception as e:
        logging.getLogger("PPV_API").warning(
            "library lookup for PPV admin page failed: %s", e,
        )
        movies_rows = []

    for row in movies_rows:
        if not row.get("ppv_available"):
            continue
        rp = row.get("realpath") or ""
        filename = os.path.basename(rp)
        if not filename:
            continue
        # Local-poster check: the PPV editor sets a sibling .jpg/.png
        # next to the file when the user picks "Use this poster" or
        # uploads one. Re-derive here the same way the listing
        # endpoint does (channel-prefixed /ppv/image URL).
        local_image = _find_local_image(os.path.splitext(rp)[0], names) if rp else None
        nfo_path = os.path.splitext(rp)[0] + ".nfo" if rp else ""
        has_nfo = bool(nfo_path) and names.exists(nfo_path)
        ch_num = representative_ppv.get("channel_number") if representative_ppv else 0
        if local_image:
            img_ext = os.path.splitext(local_image)[1]
            base_name = os.path.splitext(filename)[0]
            image_url = f"/ppv/image/{ch_num}/{base_name}{img_ext}"
            has_image = True
        else:
            image_url = row.get("image_url")
            has_image = bool(image_url)

        nfo = NFOData(
            title=row.get("title") or filename,
            info=row.get("release_year") or "",
            description=row.get("description") or "",
        )

        # Match-source heuristic mirrors _scan_via_library + the
        # legacy disk-scan path so the admin filter buttons (NFO /
        # TMDB / Unmatched) keep working unchanged.
        if has_nfo:
            match_source = "nfo"
        elif has_image and image_url and image_url.startswith("http"):
            match_source = "tmdb"
        elif (row.get("title") and row.get("title") != os.path.splitext(filename)[0]) \
                or row.get("description"):
            match_source = "tmdb"
        else:
            match_source = "filename"

        all_entries.append(PPVMovieEntry(
            channel_number=ch_num,
            network_name=(representative_ppv or {}).get("network_name", "PPV"),
            filename=filename,
            video_path=row.get("path") or rp,
            nfo=nfo,
            has_nfo=has_nfo,
            has_image=has_image,
            image_url=image_url,
            match_source=match_source,
            entry_id=row.get("id"),
            credits_cost=int(row.get("ppv_price") or 1),
            rented=(filename in rented_set),
            duration=row.get("duration"),
            genres=_parse_genres(row.get("genres")),
        ))

    return PPVAllMoviesResponse(total=len(all_entries), movies=all_entries)


@router.post("/{channel_number}/{filename}/tmdb-search", dependencies=[Depends(require_capability("system.ppv"))])
def ppv_tmdb_search(channel_number: int, filename: str, body: TMDBSearchRequest):
    """Search TMDB with a custom query and return multiple candidate
    movies so the user can pick the right match."""
    from krevon.server.api.role_guard import require_master
    require_master()
    _resolve_ppv_station_and_video(channel_number, filename)  # validates
    helper = get_tmdb_helper()
    if not helper.is_configured():
        raise HTTPException(status_code=400, detail="TMDB API key not configured")
    results = helper.search_movies_multi(body.query, year=body.year, limit=body.limit or 10)
    return {"results": results}


def _resync_library_entry(file_path: str, *, allow_live_tmdb: bool = True) -> None:
    """After a PPV edit changes the on-disk NFO / poster / TMDB cache
    for a single file, re-scan that one file into library_entries so
    the change shows up immediately. Without this the user would see
    their edit not reflected until the next library rescan tick (up
    to an hour).

    ``allow_live_tmdb=True`` (the default) means: if local sources
    (NFO + local poster + TMDB cache) all came up empty, make a LIVE
    TMDB call to populate the cache + the library row. This is
    appropriate for user-triggered edits (the user is actively
    waiting).

    Note: the library scanner now ALSO makes bounded live TMDB calls
    on its periodic ticks (see library_scanner._resolve_meta's "3b"
    step + `library_live_tmdb_*` config keys), but only when called
    with a category argument — which this resync helper intentionally
    does not pass. That preserves the unbudgeted, always-on semantics
    callers here expect: a user editing a single file should never be
    blocked by the scanner's per-scan budget being exhausted.

    Best-effort — swallows errors so an edit never fails because of
    a library hiccup."""
    try:
        from krevon.library_scanner import LibraryScanner
        scanner = LibraryScanner()
        meta = scanner._resolve_meta(file_path)

        # If local + cached sources can't fill description/poster,
        # do a live TMDB fetch to refresh both the cache and our
        # in-flight meta dict. This is what the pre-v1.5 PPV
        # content_dir listing did inline; we have to do it
        # explicitly now because the library scanner deliberately
        # never calls the network.
        #
        # Title-overwrite rule: when there's NO sibling NFO, the
        # title in `meta` was filled by the basename-cleanup
        # fallback ("Ginger Snaps Back The Beginning 2004"). If
        # TMDB returns a real title ("Ginger Snaps Back: The
        # Beginning"), prefer it — basename-cleanup is the
        # last-resort fallback, not a source we should keep when
        # better data is available. With an NFO present, the user
        # explicitly set a title; preserve it.
        nfo_exists = os.path.exists(os.path.splitext(file_path)[0] + ".nfo")
        if allow_live_tmdb and (not meta.get("description")
                                or not meta.get("image_url")
                                or not nfo_exists):
            try:
                helper = get_tmdb_helper()
                if helper and helper.is_configured():
                    base_name = os.path.splitext(os.path.basename(file_path))[0]
                    tmdb = helper.search_movie(base_name)  # warms cache
                    if tmdb:
                        # Title: overwrite when no NFO (basename
                        # fallback loses to TMDB); otherwise
                        # preserve user-curated NFO title.
                        if not nfo_exists and tmdb.get("title"):
                            meta["title"] = tmdb["title"]
                        elif not meta.get("title"):
                            meta["title"] = tmdb.get("title") or meta["title"]
                        if not meta.get("release_year"):
                            rd = tmdb.get("release_date") or ""
                            meta["release_year"] = rd[:4] if rd else None
                        if not meta.get("description"):
                            meta["description"] = tmdb.get("overview") or None
                        if not meta.get("image_url"):
                            meta["image_url"] = tmdb.get("poster_url")
            except Exception as e:  # noqa: BLE001
                logging.getLogger("PPV_API").debug(
                    "live TMDB resync failed for %s: %s", file_path, e,
                )

        # Reconstruct the same fields the scanner would on a full pass.
        from krevon.media_processor import MediaProcessor
        duration = MediaProcessor._get_duration(file_path)
        if duration is None or duration <= 0:
            logging.getLogger("PPV_API").debug(
                "_resync_library_entry: skipping %s (no duration)", file_path,
            )
            return

        realpath = os.path.realpath(file_path)
        from krevon.media_path import to_library_path
        player_path = to_library_path(file_path)

        # Look up the existing row to preserve its category /
        # derived_tag / content_type fields (the scanner sets these
        # based on which library_root walk produced the row; we don't
        # know that context here so we copy from the existing row).
        existing = scanner.io.get_entry_by_realpath(realpath) or {}
        scanner.io.upsert_entry(
            realpath=realpath,
            path=player_path,
            title=meta["title"],
            duration=float(duration),
            derived_tag=existing.get("derived_tag"),
            content_type=existing.get("content_type") or "feature",
            media_type=existing.get("media_type") or "video",
            category=existing.get("category"),
            description=meta["description"],
            release_year=meta["release_year"],
            image_url=meta["image_url"],
        )
    except Exception as e:  # noqa: BLE001
        logging.getLogger("PPV_API").warning(
            "library resync failed for %s: %s", file_path, e,
        )


@router.put("/{channel_number}/{filename}/metadata", dependencies=[Depends(require_capability("system.ppv"))])
def ppv_save_metadata(channel_number: int, filename: str, body: PPVMetadataRequest):
    """Write NFO and (optionally) download a TMDB poster for this movie.
    Overwrites any existing NFO/poster for this file. Also re-scans
    the file into library_entries so the edit shows up immediately
    (without waiting for the next periodic library scan tick)."""
    from krevon.server.api.role_guard import require_master
    require_master()
    station, _cdir, base_path = _resolve_ppv_station_and_video(channel_number, filename)

    nfo_path = base_path + ".nfo"
    _write_nfo(nfo_path, body.title, body.info, body.description)

    image_path = None
    if body.poster_url:
        # Remove any existing poster variants first, then save as .jpg
        _remove_local_posters(base_path)
        image_path = base_path + ".jpg"
        ok = get_tmdb_helper().download_poster(body.poster_url, image_path)
        if not ok:
            raise HTTPException(status_code=502, detail="Poster download failed")

    _invalidate_tmdb_cache(os.path.splitext(filename)[0])

    # v1.5 — push the edit straight into the library so the next
    # /ppv/{channel} listing (which now reads from library) shows the
    # update immediately, instead of waiting for the periodic
    # rescanner. Use the base_path the resolver gave us — that's the
    # actual on-disk file regardless of whether the station's legacy
    # content_dir field points at it.
    video_path = base_path + os.path.splitext(filename)[1]
    _resync_library_entry(video_path)

    return {
        "ok": True,
        "nfo_path": nfo_path,
        "image_path": image_path,
    }


@router.delete("/{channel_number}/{filename}/metadata", dependencies=[Depends(require_capability("system.ppv"))])
def ppv_clear_metadata(channel_number: int, filename: str):
    """Remove manual NFO and local poster so the movie reverts to TMDB
    auto-matching on the next scan. Also re-syncs the library entry
    so the revert is immediately visible."""
    from krevon.server.api.role_guard import require_master
    require_master()
    station, _cdir, base_path = _resolve_ppv_station_and_video(channel_number, filename)

    nfo_path = base_path + ".nfo"
    nfo_removed = False
    if os.path.exists(nfo_path):
        try:
            os.remove(nfo_path)
            nfo_removed = True
        except OSError as e:
            logging.getLogger("PPV_API").warning("Failed to remove %s: %s", nfo_path, e)

    images_removed = _remove_local_posters(base_path)
    _invalidate_tmdb_cache(os.path.splitext(filename)[0])

    # v1.5 — refresh the library row from the now-cleared on-disk
    # state. With NFO + local posters gone, _resolve_meta will fall
    # back to TMDB cache (or basename for title). The PPV listing
    # picks up the reverted state on the next request. Use the
    # base_path the resolver gave us so the path is correct even
    # when the station's legacy content_dir doesn't exist.
    video_path = base_path + os.path.splitext(filename)[1]
    _resync_library_entry(video_path)

    return {
        "ok": True,
        "nfo_removed": nfo_removed,
        "images_removed": images_removed,
    }


@router.post("/{channel_number}/{filename}/upload-poster", dependencies=[Depends(require_capability("system.ppv"))])
async def ppv_upload_poster(channel_number: int, filename: str, request: Request):
    """Save a user-uploaded image file as the poster for this movie.
    Accepts multipart/form-data with field name 'file'."""
    from krevon.server.api.role_guard import require_master
    require_master()
    from fastapi import UploadFile, File  # lazy — only needed here

    _station, _cdir, base_path = _resolve_ppv_station_and_video(channel_number, filename)

    form = await request.form()
    upload = form.get("file")
    if upload is None or not hasattr(upload, "filename"):
        raise HTTPException(status_code=400, detail="No file uploaded (expected 'file' form field)")

    ext = os.path.splitext(upload.filename)[1].lower()
    if ext not in IMAGE_EXTENSIONS:
        raise HTTPException(status_code=400, detail=f"Only {IMAGE_EXTENSIONS} accepted")

    # Stream-with-cap: read in 64 KB chunks straight to a temp file
    # while tracking the running byte count. Aborts (and removes the
    # partial file) the moment we cross the 10 MB cap. Without this,
    # `await upload.read()` would buffer the full upload into memory
    # before the size check, so a malicious 1 GB upload would OOM the
    # master container before ever hitting the cap line.
    MAX_BYTES = 10 * 1024 * 1024
    CHUNK = 64 * 1024

    image_path = base_path + ext
    tmp = image_path + ".tmp"
    bytes_written = 0
    try:
        with open(tmp, "wb") as f:
            while True:
                chunk = await upload.read(CHUNK)
                if not chunk:
                    break
                bytes_written += len(chunk)
                if bytes_written > MAX_BYTES:
                    # Don't bother writing the chunk — we're rejecting
                    # the upload. Clean up below.
                    raise HTTPException(
                        status_code=400,
                        detail="Image exceeds 10 MB limit",
                    )
                f.write(chunk)
    except HTTPException:
        # Remove partial file before bubbling
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise

    # Remove other-extension posters so which-one-wins is unambiguous.
    # Done AFTER the size check so a rejected upload doesn't wipe an
    # existing valid poster.
    _remove_local_posters(base_path)

    os.chmod(tmp, 0o644)
    os.replace(tmp, image_path)

    base_name = os.path.splitext(filename)[0]
    image_url = f"/ppv/image/{channel_number}/{base_name}{ext}"

    # v1.5 — push poster change into the library row so the next
    # PPV listing call returns the new poster (the listing's local-
    # poster check re-derives the URL, but the library's image_url
    # column also gets refreshed for any other library consumer).
    # base_path comes from the resolver — actual on-disk path,
    # regardless of station.content_dir.
    video_path = base_path + os.path.splitext(filename)[1]
    _resync_library_entry(video_path)


# =====================================================================
# Browser-streaming endpoints (PPV in the web portal)
# =====================================================================
#
# Lets a renter watch their movie inside the portal/browser without
# leaving the dashboard. Two backends pickable per file:
#
#   - "direct"  for browser-native containers/codecs (h264 MP4 etc.) —
#               byte-range stream of the source file. No transcode,
#               native seek, near-zero CPU.
#   - "hls"     for everything else — mpv+ffmpeg pipeline cloned
#               from livetv_broadcaster, per-rental session lifetime.
#               (Implemented in a follow-up step; the start endpoint
#               below already negotiates the right backend.)
#
# Auth gate: short-lived HMAC-signed tokens. Browser asks
# POST /ppv/stream/start with a basename it has rented, gets back a
# token + a stream URL, and presents the token on every subsequent
# /ppv/stream/<token>/... request. The stream endpoint re-checks the
# rental ledger on every request so a mid-week revoke takes effect
# immediately.

def _token_id(token: str) -> str:
    """Short stable identifier for a session, derived from the token.

    Used as the per-session directory name and as the URL slug for the
    playlist + segment endpoints. The token itself is long and contains
    base64 characters that aren't ideal in URLs/dirs; the id is a
    12-hex-char sha256 prefix of the token bytes — collision-free in
    practice for the active-session set.
    """
    import hashlib
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:12]


def _broadcaster_config():
    """Read PPV stream encoder settings from main_config.json. Falls
    back to BroadcasterConfig defaults when keys are missing."""
    from krevon.web_hls import BroadcasterConfig
    cfg = BroadcasterConfig()
    try:
        from krevon.station_io import StationIO
        mc = StationIO().load_main_config() or {}
        s = (mc.get("ppv_stream") or {}) if isinstance(mc, dict) else {}
        # video_width is no longer a config field — output dims are
        # derived per-source from the probed display aspect, with
        # video_height as the ceiling. video_width values in old
        # configs are silently ignored.
        cfg.enabled            = bool(s.get("enabled",            cfg.enabled))
        cfg.subtitle_burn_in   = bool(s.get("subtitle_burn_in",    cfg.subtitle_burn_in))
        cfg.video_height       = int(s.get("video_height",       cfg.video_height))
        cfg.video_fps          = int(s.get("video_fps",          cfg.video_fps))
        cfg.video_bitrate_kbps = int(s.get("video_bitrate_kbps", cfg.video_bitrate_kbps))
        cfg.audio_bitrate_kbps = int(s.get("audio_bitrate_kbps", cfg.audio_bitrate_kbps))
        cfg.x264_preset        = str(s.get("x264_preset",        cfg.x264_preset))
        cfg.hls_segment_seconds= int(s.get("hls_segment_seconds",cfg.hls_segment_seconds))
        cfg.max_concurrent     = int(s.get("max_concurrent",     cfg.max_concurrent))
        cfg.idle_timeout_seconds = int(s.get("idle_timeout_seconds", cfg.idle_timeout_seconds))
    except Exception as e:
        logging.getLogger("PPV_API").warning("ppv_stream config read failed: %s", e)
    return cfg


def _resolve_rented_movie(filename: str) -> str:
    """Find the realpath for a rented basename.

    Walks library_entries movies for an exact basename match. Returns
    the realpath. Raises HTTPException(404) if no match exists on disk.

    Channel number is intentionally NOT required: PPV rentals are
    week-scoped at the user level, not channel-scoped, so we don't
    need the original purchase context to resume streaming.
    """
    if not filename or "/" in filename or filename.startswith("."):
        raise HTTPException(status_code=400, detail="invalid filename")
    try:
        from krevon.library_io import LibraryIO
        rows = LibraryIO().list_entries(category="movies", limit=0)
    except Exception:
        rows = []
    for row in rows:
        rp = row.get("realpath") or ""
        if rp and os.path.basename(rp) == filename and os.path.isfile(rp):
            return rp
    raise HTTPException(status_code=404, detail=f"File not found: {filename}")


class _StreamStartBody(BaseModel):
    filename: str
    channel_number: Optional[int] = None  # accepted for context but optional


@router.post("/stream/start")
async def stream_start(body: _StreamStartBody) -> Dict[str, Any]:
    """Provision a browser-stream session for a movie the caller has
    rented. Validates rental + file existence, picks the backend
    (direct vs HLS), mints a signed token, and returns the stream URL
    the browser should hit.

    Body:
      { "filename": "<basename>", "channel_number": <int, optional> }

    On player boxes: this is forwarded to master. Master holds the
    media filesystem AND the token-signing secret, so it's the only
    box that can both validate the file and mint a usable token. We
    rewrite the returned `stream_url` to an absolute master URL so
    the browser bypasses the player entirely on subsequent byte-range
    requests (one-hop, no proxy bandwidth).
    """
    filename = (body.filename or "").strip()
    if not filename:
        raise HTTPException(status_code=400, detail="filename required")

    # Master-side enabled gate. Mirrors livetv_enabled — when an
    # operator flips the toggle off on the admin page, /stream/start
    # 503s and the browser surfaces "PPV streaming is disabled" rather
    # than spinning up an encoder we'd immediately tear down. Player-
    # forward path skips this and lets master's check fire (single
    # source of truth — main_config.json lives on master only).
    from krevon.server.api.role_guard import is_player
    if not is_player():
        cfg_check = _broadcaster_config()
        if not getattr(cfg_check, "enabled", True):
            raise HTTPException(
                status_code=503,
                detail="PPV browser streaming is disabled by the operator.",
            )

    # Player → master forward.
    from krevon.server.api.role_guard import is_player
    if is_player():
        from krevon.server.api._master_proxy import _master_url
        master = _master_url()
        if not master:
            raise HTTPException(
                status_code=503,
                detail="This is a player box but master_url is not configured.",
            )
        try:
            import asyncio as _asyncio
            import requests as _requests
            # Long timeout: master's stream_start blocks for up to
            # ~30s waiting for the broadcaster's first HLS segment so
            # the URL we hand back is immediately fetchable. Forward
            # timeout has to outlast that.
            r = await _asyncio.to_thread(
                _requests.post,
                f"{master.rstrip('/')}/ppv/stream/start",
                json={"filename": filename,
                      "channel_number": body.channel_number},
                timeout=45,
            )
        except Exception as e:
            raise HTTPException(status_code=504,
                                detail=f"Master at {master} unreachable: {e}")
        if not r.ok:
            try:
                detail = r.json().get("detail") or r.text
            except Exception:
                detail = r.text
            raise HTTPException(status_code=r.status_code, detail=detail)
        out = r.json()
        # Rewrite stream_url to an absolute URL pointing at master.
        # Browser fetches bytes from master directly — no double-hop
        # through the player's HTTP listener. Token was minted with
        # master's secret so only master can verify it.
        url = out.get("stream_url") or ""
        if url.startswith("/"):
            out["stream_url"] = f"{master.rstrip('/')}{url}"
        return out

    # Master / standalone path.
    try:
        from krevon.ppv_credit_io import PPVCreditIO
        rented = PPVCreditIO().rented_filenames_this_week()
    except Exception as e:
        logging.getLogger("PPV_API").warning("rental check failed: %s", e)
        raise HTTPException(status_code=503, detail="rental ledger unavailable")
    if filename not in rented:
        raise HTTPException(
            status_code=403,
            detail=f"{filename!r} is not currently rented this week.",
        )

    realpath = _resolve_rented_movie(filename)

    # Mint the token + spin up an on-demand HLS session. Switched from
    # the linear-encoder model (ppv_stream_broadcaster) to web_hls's
    # segment-on-demand model so the user can scrub anywhere in the
    # movie instantly — same fix that landed for library playback in
    # C.2.1. We probe the source duration via ffprobe at session start
    # (PPV doesn't track durations like library_entries does).
    from krevon.ppv_stream_tokens import mint_token
    from krevon import web_hls
    try:
        duration_seconds = web_hls.probe_duration_seconds(realpath)
    except RuntimeError as e:
        raise HTTPException(
            status_code=500,
            detail=f"Couldn't probe source duration: {e}",
        )
    token = mint_token(filename)
    tid = _token_id(token)
    bc_cfg = _broadcaster_config()
    try:
        sess = web_hls.get_registry().start(
            token_id=tid,
            entry_uuid=filename,    # opaque session label; PPV keys by basename
            source_realpath=realpath,
            duration_seconds=duration_seconds,
            broadcaster_config=bc_cfg,
        )
    except Exception as e:  # noqa: BLE001
        raise HTTPException(
            status_code=500,
            detail=f"Couldn't start stream session: {e}",
        )
    # Master playlist is always the entry — it advertises every
    # quality variant + every subtitle track. Same shape as the
    # library /hls/start response.
    return {
        "ok":          True,
        "kind":        "hls",
        "token":       token,
        "token_id":    tid,
        # Full signed token in the URL path. hls.js resolves relative
        # variant + segment URLs against this base, so the token flows
        # on every fetch automatically. See _authorize_stream_token
        # below for the per-request gate.
        "stream_url":  f"/ppv/stream/{token}/master.m3u8",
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
        "expires_at":  None,
    }


def _authorize_stream_token(token: str) -> tuple:
    """Verify a stream token on every fetch + confirm the rental is
    still active in the ledger. Returns (parsed_token, token_id).
    Raises HTTPException with the right status on any failure.

    Closes the review P1-01 auth bypass identified in the 2026-05-08
    review: prior code only verified at /stream/start and trusted the
    token_id prefix on subsequent fetches, so a leaked token_id let
    anyone stream forever past the rental window.
    """
    from krevon.ppv_stream_tokens import verify_token, TokenError
    try:
        parsed = verify_token(token)
    except TokenError as e:
        raise HTTPException(status_code=401, detail=f"bad token: {e}")
    # Re-check the rental ledger every fetch. Catches:
    #   - operator revoked the rental mid-session
    #   - the rental's weekly window rolled over while playing
    #   - basename was somehow tampered with (HMAC catches it earlier,
    #     but defense-in-depth)
    try:
        from krevon.ppv_credit_io import PPVCreditIO
        rented = PPVCreditIO().rented_filenames_this_week()
    except Exception as e:
        logging.getLogger("PPV_API").warning("rental check failed: %s", e)
        raise HTTPException(status_code=503, detail="rental ledger unavailable")
    if parsed.basename not in rented:
        raise HTTPException(
            status_code=403,
            detail="Rental window has ended. Reload and rent again to keep watching.",
        )
    return parsed, _token_id(token)


@router.get("/stream/{token}/master.m3u8")
def stream_master(token: str):
    """Master playlist referencing the video media playlist + per-track
    subtitle playlists. /stream/start returns this URL whenever subs
    were discovered for the rental's source file."""
    parsed, tid = _authorize_stream_token(token)
    from krevon import web_hls
    sess = web_hls.get_registry().get(tid)
    if sess is None:
        raise HTTPException(status_code=404, detail="no active stream session")
    if os.path.basename(sess.source_realpath) != parsed.basename:
        raise HTTPException(status_code=403, detail="token does not match session source")
    if not os.path.isfile(sess.master_path):
        try:
            sess.write_playlist()
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=f"Couldn't write master playlist: {e}")
    if not os.path.isfile(sess.master_path):
        # No subs after all — fall back to media playlist.
        return FileResponse(sess.manifest_path, media_type="application/vnd.apple.mpegurl")
    sess.touch()
    return FileResponse(sess.master_path, media_type="application/vnd.apple.mpegurl")


@router.get("/stream/{token}/subs/{track_idx}/playlist.m3u8")
def stream_subs_playlist(token: str, track_idx: int):
    """Subtitle media playlist for one track of the active rental."""
    parsed, tid = _authorize_stream_token(token)
    from krevon import web_hls
    sess = web_hls.get_registry().get(tid)
    if sess is None:
        raise HTTPException(status_code=404, detail="no active stream session")
    if os.path.basename(sess.source_realpath) != parsed.basename:
        raise HTTPException(status_code=403, detail="token does not match session source")
    path = os.path.join(sess.output_dir, "subs", str(int(track_idx)), "playlist.m3u8")
    if not os.path.isfile(path):
        try:
            sess.write_playlist()
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=f"Couldn't write subtitle playlist: {e}")
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="subtitle track not found")
    sess.touch()
    return FileResponse(path, media_type="application/vnd.apple.mpegurl")


@router.get("/stream/{token}/subs/{track_idx}/subs.vtt")
def stream_subs_vtt(token: str, track_idx: int):
    """Per-track WebVTT for the active rental, extracted JIT on first
    fetch and cached on disk for the session's lifetime."""
    parsed, tid = _authorize_stream_token(token)
    from krevon import web_hls
    sess = web_hls.get_registry().get(tid)
    if sess is None:
        raise HTTPException(status_code=404, detail="no active stream session")
    if os.path.basename(sess.source_realpath) != parsed.basename:
        raise HTTPException(status_code=403, detail="token does not match session source")
    sess.touch()
    try:
        path = sess.subtitle_vtt_path(int(track_idx))
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))
    return FileResponse(path, media_type="text/vtt")


@router.get("/stream/{token}/q/{quality}/playlist.m3u8")
def stream_quality_playlist(token: str, quality: str):
    """Per-quality media playlist for an active rental."""
    parsed, tid = _authorize_stream_token(token)
    from krevon import web_hls
    sess = web_hls.get_registry().get(tid)
    if sess is None:
        raise HTTPException(status_code=404, detail="no active stream session")
    if os.path.basename(sess.source_realpath) != parsed.basename:
        raise HTTPException(status_code=403,
                            detail="token does not match session source")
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


@router.get("/stream/{token}/q/{quality}/{segment_name}")
async def stream_quality_segment(token: str, quality: str, segment_name: str):
    """Per-quality HLS .ts segment for an active rental. Encoded JIT
    if cold; cached on disk for the session's lifetime. Runs on the
    segment pool, never the server's shared workers."""
    from krevon import web_hls
    return await web_hls.run_segment_work(
        _stream_quality_segment, token, quality, segment_name)


def _stream_quality_segment(token: str, quality: str, segment_name: str):
    parsed, tid = _authorize_stream_token(token)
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
    if os.path.basename(sess.source_realpath) != parsed.basename:
        raise HTTPException(status_code=403,
                            detail="token does not match session source")
    sess.touch()
    try:
        path = sess.segment_path(quality, idx)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))
    return FileResponse(path, media_type="video/mp2t")


class _StreamHeartbeatBody(BaseModel):
    watched_seconds: float = 0.0


@router.post("/stream/{token}/heartbeat")
def stream_heartbeat(token: str, body: _StreamHeartbeatBody) -> Dict[str, Any]:
    """Browser pings periodically with running watched_seconds. Also
    touches the broadcaster so the idle reaper doesn't tear it down
    while playback is happening (a paused video stops triggering
    segment fetches; the heartbeat keeps the session alive).

    Uses the same _authorize_stream_token gate as playlist + segment
    fetches so a heartbeat can't keep a session alive after the
    rental ends.
    """
    parsed, tid = _authorize_stream_token(token)
    # Refresh session liveness.
    try:
        from krevon import web_hls
        sess = web_hls.get_registry().get(tid)
        if sess is not None:
            sess.touch()
    except Exception:
        pass
    return {"ok": True, "basename": parsed.basename, "watched_seconds": body.watched_seconds}


@router.post("/stream/{token}/stop")
def stream_stop(token: str, body: _StreamHeartbeatBody) -> Dict[str, Any]:
    """Browser signals the user closed the player or playback ended.
    Tear down the broadcaster (kills mpv+ffmpeg, removes the session
    work dir, releases the concurrency slot) and finalize the watch
    in the credit ledger using the last reported watched_seconds.
    """
    from krevon.ppv_stream_tokens import verify_token, TokenError
    try:
        parsed = verify_token(token)
    except TokenError as e:
        raise HTTPException(status_code=401, detail=f"bad token: {e}")
    # Stop the on-demand session first so the work dir cleans up even
    # if the finalize_watch call hits an exception path.
    try:
        from krevon import web_hls
        web_hls.get_registry().release(_token_id(token), reason="explicit_stop")
    except Exception as e:
        logging.getLogger("PPV_API").warning(
            "web_hls release failed for %s: %s", parsed.basename, e,
        )
    try:
        from krevon.ppv_credit_io import PPVCreditIO
        result = PPVCreditIO().finalize_watch(parsed.basename, float(body.watched_seconds or 0))
    except Exception as e:
        logging.getLogger("PPV_API").warning("finalize_watch failed for %s: %s",
                                              parsed.basename, e)
        return {"ok": False, "error": str(e)}
    return {"ok": True, "basename": parsed.basename, "result": result}
